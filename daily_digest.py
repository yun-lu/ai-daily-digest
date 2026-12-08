import calendar
import os
import smtplib
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr

import feedparser
from openai import OpenAI

# 1. 核心订阅源列表（覆盖 Gemini, Antigravity, OpenAI Codex 官方论坛与高频社区）
RSS_FEEDS = {
    "Google AI 论坛 - Antigravity": "https://discuss.ai.google.dev/c/antigravity/64.rss",
    "Google AI 论坛 - Gemini": "https://discuss.ai.google.dev/c/gemini-api/4.rss",
    "OpenAI 开发者社区": "https://community.openai.com/latest.rss",
    "Gemini CLI 官方讨论区": "https://github.com/google-gemini/gemini-cli/discussions.atom",
    "OpenAI Codex CLI 更新日志": "https://github.com/openai/codex/releases.atom",
    "Reddit - Google Antigravity": "https://www.reddit.com/r/google_antigravity/.rss",
    "Reddit - ClaudeCode/AI CLI": "https://www.reddit.com/r/ClaudeCode/.rss",
    "Linux.do 开发调优板块": "https://linux.do/c/develop/4.rss",
}

USER_AGENT = "Mozilla/5.0 (compatible; AIDailyDigest/1.0)"


def fetch_recent_posts(hours=24):
    """严格抓取过去 24 小时内新发布的帖子（过滤被顶起来的陈年旧帖）"""
    cutoff_time = datetime.now(timezone.utc) - timedelta(hours=hours)
    beijing_tz = timezone(timedelta(hours=8))
    collected = []

    for source_name, url in RSS_FEEDS.items():
        try:
            feed = feedparser.parse(url, agent=USER_AGENT)
            is_release_feed = url.endswith("releases.atom")
            for entry in feed.entries:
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

                pub_bj = pub_dt.astimezone(beijing_tz).strftime("%Y-%m-%d %H:%M")
                title = entry.get("title", "无标题").strip()
                link = entry.get("link", "")
                summary = entry.get("summary", "")[:350].replace("\n", " ")
                collected.append(
                    f"- [{source_name}] ({pub_bj} 北京时间) {title}\n"
                    f"  链接: {link}\n"
                    f"  摘要: {summary}"
                )
        except Exception as e:
            print(f"抓取失败 {source_name}: {e}")

    return "\n".join(collected)


def summarize_with_ai(raw_posts):
    """调用大模型过滤水帖与过时内容，整理为中文简报"""
    if not raw_posts.strip():
        return "过去 24 小时内暂无 Gemini / Antigravity / Codex 相关的新动态。"

    beijing_now = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime(
        "%Y-%m-%d %H:%M"
    )

    # 兼容 OpenAI / DeepSeek / Gemini (OpenAI 兼容接口)
    base_url = os.environ.get("LLM_BASE_URL") or "https://api.openai.com/v1"
    client = OpenAI(
        api_key=os.environ["LLM_API_KEY"],
        base_url=base_url,
    )

    prompt = f"""你是一个资深 AI 开发者情报助手。当前北京时间是 {beijing_now}。
以下是抓取到的过去 24 小时内的技术社区帖子列表（每条均附带北京时间发布时间）：

{raw_posts}

请严格按以下要求整理成一封结构清晰的中文每日简报（纯文本或轻量排版，方便邮件阅读）：
1. **严格把控时效性**：这是每日情报简报，**只保留过去 24 小时内真正新发布的动态**；坚决剔除置顶帖、长期汇总贴、被新评论顶起来的旧帖，以及明显涉及过时日期或旧版本的陈旧信息。
2. **严格过滤主题**：只保留与 **Gemini / Gemini CLI、Google Antigravity、OpenAI Codex** 强相关的帖子；剔除无关话题、纯灌水或无实质内容的求助帖。
3. **重点提炼**：优先提取【官方新功能与更新】、【配额(Quota)与重置规则变化】、【实战配置技巧与避坑经验】。
4. **输出格式**：按主题分类（如：一、Google Antigravity 与 Gemini；二、OpenAI Codex；三、社区实战与避坑），每条标注发布时间（如 `[MM-DD HH:MM]`），用 1-2 句话概括核心结论并附上原帖链接。如果某类没有符合时效性的内容则略过该分类；如果全部都没有，请直接回复"过去 24 小时内暂无值得关注的新动态"。"""

    create_kwargs = {
        "model": os.environ.get("LLM_MODEL") or "gpt-4o-mini",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.3,
    }
    # DeepSeek 混合推理模型默认开启思考模式，日报筛选关闭思考可大幅节省输出 token 费用
    if "deepseek.com" in base_url:
        create_kwargs["extra_body"] = {"thinking": {"type": "disabled"}}

    response = client.chat.completions.create(**create_kwargs)
    return response.choices[0].message.content


def send_email(content):
    """通过 SMTP 发送邮件"""
    smtp_server = os.environ["SMTP_SERVER"]  # 例如 smtp.gmail.com 或 smtp.qq.com
    smtp_port = int(os.environ.get("SMTP_PORT") or 465)
    sender = os.environ["EMAIL_SENDER"]
    password = os.environ["EMAIL_PASSWORD"]  # 邮箱应用专用密码 / SMTP 授权码
    receiver = os.environ["EMAIL_RECEIVER"]

    beijing_date = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
    subject = f"【AI 社区日报】Gemini / Antigravity / Codex 精选 ({beijing_date})"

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
