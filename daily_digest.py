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
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            data = json.loads(
                urllib.request.urlopen(req, timeout=8).read().decode("utf-8", errors="ignore")
            )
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
            feed = feedparser.parse(url, agent=USER_AGENT)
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

请严格按以下要求整理成一封高信息密度、结构清晰的中文每日 AI 情报简报（纯文本或轻量排版，方便邮件快速阅读）：
1. **严格把控时效性**：只保留过去 24 小时内真正新发布的内容；坚决剔除置顶帖、长期汇总贴、被新回复顶起的旧帖，以及明显涉及过时日期或旧版本的信息。
2. **宁缺毋滥、优先热门**：剔除无关的泛科技/消费新闻、纯灌水、低价值求助帖和软文广告；优先挑选**高热度、大厂动态、新模型/新工具发布、配额/价格变动、重磅开源项目及实战避坑**。
3. **按四大板块输出**（每条前标注北京时间 `[MM-DD HH:MM]`，用 1-2 句话讲清核心事实/结论并附上原链接；同类重复报道请合并为一条）：
   - **一、Google AI / OpenAI / Claude 核心动态**（重点覆盖 Gemini、Gemini CLI、Google Antigravity、OpenAI / Codex、Anthropic / Claude / Claude Code 的官方更新、配额变化与社区实战避坑）
   - **二、全球 AI 热门动态**（海外 AI 大厂、开源模型/Hugging Face/LocalLLaMA 热门项目、行业重大事件与前沿进展）
   - **三、中国国内 AI 热门动态**（DeepSeek、通义千问 Qwen、豆包、Kimi、智谱 GLM、MiniMax 等国产大模型与国内 AI 行业/开发者社区热点）
   - **四、今日风向速览**（用 2-3 句话提炼今天最值得关注的趋势或动作建议）
如果某个板块过去 24 小时确实没有高价值新内容，可简短注明"今日暂无重点更新"或略过。"""

    create_kwargs = {
        "model": os.environ.get("LLM_MODEL") or "gpt-4o-mini",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.3,
        "max_tokens": 1800,
    }
    # DeepSeek 开启思考模式，并调大 max_tokens（思考过程与正文共享输出预算，避免正文截断）
    if "deepseek.com" in base_url:
        create_kwargs["extra_body"] = {"thinking": {"type": "enabled"}}
        create_kwargs["max_tokens"] = 8192

    response = client.chat.completions.create(**create_kwargs)
    return (response.choices[0].message.content or "").strip()


def send_email(content):
    """通过 SMTP 发送邮件"""
    smtp_server = os.environ["SMTP_SERVER"]  # 例如 smtp.gmail.com 或 smtp.qq.com
    smtp_port = int(os.environ.get("SMTP_PORT") or 465)
    sender = os.environ["EMAIL_SENDER"]
    password = os.environ["EMAIL_PASSWORD"]  # 邮箱应用专用密码 / SMTP 授权码
    receiver = os.environ["EMAIL_RECEIVER"]

    beijing_date = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
    subject = f"【AI 每日情报】Google / OpenAI / Claude 与全球/中国 AI 热点 ({beijing_date})"

    msg = MIMEText(content, "plain", "utf-8")
    msg["From"] = formataddr((str(Header("AI 情报助手", "utf-8")), sender))
    msg["To"] = receiver
    msg["Subject"] = Header(subject, "utf-8")

    with smtplib.SMTP_SSL(smtp_server, smtp_port) as server:
        server.login(sender, password)
        server.sendmail(sender, [receiver], msg.as_string())
    print("邮件发送成功！")


if __name__ == "__main__":
    posts = fetch_recent_posts(hours=24)
    digest = summarize_with_ai(posts)
    send_email(digest)
