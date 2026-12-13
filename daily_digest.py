import calendar
import os
from datetime import datetime, timedelta, timezone

from email_utils import (
    BEIJING_TZ,
    call_llm,
    clean_text,
    fetch_hot_board,
    get_beijing_now,
    parse_feed_with_cn_fallback,
    save_daily_archive,
    send_html_email,
)

RSS_FEEDS = {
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
    "Hacker News AI 热门": "https://hnrss.org/newest?q=AI+OR+LLM+OR+OpenAI+OR+Gemini+OR+Claude+OR+DeepSeek&points=50",
    "TechCrunch AI": "https://techcrunch.com/category/artificial-intelligence/feed/",
    "The Verge AI": "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
    "Hugging Face 官方博客": "https://huggingface.co/blog/feed.xml",
    "Reddit - LocalLLaMA 开源热门": "https://www.reddit.com/r/LocalLLaMA/top/.rss?t=day",
    "机器之心": "https://www.jiqizhixin.com/rss",
    "量子位": "https://www.qbitai.com/feed",
    "36氪": "https://36kr.com/feed",
    "V2EX 技术板块": "https://www.v2ex.com/feed/tab/tech.xml",
    "Linux.do 开发调优板块": "https://linux.do/c/develop/4.rss",
}
USER_AGENT = "Mozilla/5.0 (compatible; AIDailyDigest/1.0)"
GENERAL_FEEDS = {"36氪", "V2EX 技术板块", "Linux.do 开发调优板块"}
AI_KEYWORDS = (
    "ai", "llm", "gpt", "openai", "codex", "gemini", "antigravity", "google", "claude",
    "anthropic", "deepseek", "qwen", "通义", "千问", "豆包", "kimi", "月之暗面", "智谱",
    "glm", "minimax", "agent", "智能体", "大模型", "人工智能", "算力", "芯片", "nvidia",
    "英伟达", "开源模型", "多模态", "cursor", "copilot", "mcp", "rag", "推理", "模型",
)


def fetch_weibo_ai_hot(limit=50):
    items = fetch_hot_board(
        "微博热搜", "https://60s.viki.moe/v2/weibo",
        "https://uapis.cn/api/v1/misc/hotboard?type=weibo", limit=limit, ua=USER_AGENT,
    )
    return [
        f"- [微博热搜#{i}] {t} | {it.get('link') or it.get('url') or ''}"
        for i, it in enumerate(items, 1)
        if (t := (it.get("title") or "").strip()) and any(k in t.lower() for k in AI_KEYWORDS)
    ]


def fetch_recent_posts(hours=24, max_per_feed=6, max_total_posts=80):
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    collected = []
    for name, url in RSS_FEEDS.items():
        if len(collected) >= max_total_posts:
            break
        try:
            feed = parse_feed_with_cn_fallback(url, user_agent=USER_AGENT)
            is_rel, need_kw, count = url.endswith("releases.atom"), name in GENERAL_FEEDS, 0
            for e in feed.entries:
                if count >= max_per_feed or len(collected) >= max_total_posts:
                    break
                pub = e.get("published_parsed") or (e.get("updated_parsed") if is_rel else None)
                if not pub:
                    continue
                dt = datetime.fromtimestamp(calendar.timegm(pub), tz=timezone.utc)
                if dt < cutoff:
                    continue
                title = clean_text(e.get("title", "无标题"), max_len=0)
                if need_kw and not any(k in title.lower() for k in AI_KEYWORDS):
                    continue
                summary = clean_text(e.get("summary", ""), max_len=120)
                collected.append(
                    f"- [{name}|{dt.astimezone(BEIJING_TZ).strftime('%m-%d %H:%M')}] {title} | {e.get('link', '')}"
                    + (f" | {summary}" if summary else "")
                )
                count += 1
        except Exception as exc:
            print(f"抓取失败 {name}: {exc}")

    weibo = fetch_weibo_ai_hot(limit=50)
    collected.extend(weibo)
    print(f"共抓取过去 {hours} 小时内有效 AI 资讯 {len(collected)} 条（其中微博热搜 AI 相关 {len(weibo)} 条）")
    return "\n".join(collected)


def summarize_with_ai(raw_posts):
    if not raw_posts.strip():
        return "过去 24 小时内暂无重要 AI 新动态。"
    prompt = f"""你是资深全球 AI 行业与开发者情报编辑。当前北京时间是 {get_beijing_now().strftime('%Y-%m-%d %H:%M')}。
以下是过去 24 小时内新发布的 AI 资讯（每条附带来源与北京时间）：

{raw_posts}

请严格按以下要求整理成一封结构清晰、高信息密度的中文【AI 每日情报】（使用标准 Markdown 排版）：
1. **开头速读提示（必须输出）**：第一行必须以 `> 速读提示：` 开头，用 1-2 句话高度概括今天最值得关注的 2-3 个核心热点。
2. **严格保鲜与高价值筛选**：只保留过去 24 小时内的新鲜动态；剔除灌水、情绪吐槽、重复搬运（同一事件合并为一条）、与 AI 无关的杂项；每条只需 1-2 句直击核心结论。
3. **纯净输出（严禁元注释）**：直接输出正式简报，绝对不要输出任何“注：已剔除…”、“说明：共XX条，未凑数”等自言自语。
4. **按三大板块分类输出**（使用 `## 一、...` 标题和有序列表 `1. `，每条格式为 `1. [MM-DD HH:MM] **核心标题**：核心结论摘要 [查看原文](完整链接)`）：
   - `## 一、Google AI / OpenAI / Claude 官方与开发工具`（精选 5-8 条：Gemini / Antigravity / OpenAI Codex / Claude Code 的官方更新、配额规则变化与实战避坑）
   - `## 二、全球热门 AI 动态`（精选 5-8 条：海外重磅模型发布、开源爆款、行业融资与重大技术突破）
   - `## 三、中国国内 AI 最新动态`（精选 5-8 条：DeepSeek、通义千问、豆包、Kimi、智谱、MiniMax 等国内大模型、芯片算力、政策与产品重磅新闻）
   若某个板块过去 24 小时内确实无有效内容，可略过该板块。"""
    return call_llm(prompt, temperature=0.3, thinking_max_tokens=32768, fallback_max_tokens=3500)


def send_email(content):
    now = get_beijing_now()
    date_s = now.strftime("%Y-%m-%d")
    send_html_email(
        subject=f"【AI 每日情报】Google / OpenAI / Claude 与全球/中国 AI 热点 ({date_s})",
        sender_name="AI 情报助手", md_content=content, receivers_raw=os.environ["EMAIL_RECEIVER"],
        accent_color="#2563eb", header_emoji="🤖",
        subtitle=f"{date_s} · 北京时间 {now.strftime('%H:%M')} 推送 · 过去 24 小时高价值精选",
        enable_poster=True, poster_badge="AI早报", poster_title="AI日报",
        poster_bg_gradient="linear-gradient(180deg, #dcf2f8 0%, #eef7fb 50%, #f4f9fc 100%)",
    )
    save_daily_archive("ai", content, date_str=date_s)


if __name__ == "__main__":
    send_email(summarize_with_ai(fetch_recent_posts(hours=24)))
