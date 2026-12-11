import html
import os
import re
import smtplib
import ssl
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from pathlib import Path

BEIJING_TZ = timezone(timedelta(hours=8))
ARCHIVE_ROOT = Path(__file__).resolve().parent / "archive"
WEEKDAYS_CN = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]

CN_DOMESTIC_DOMAINS = (
    ".cn",
    "jiqizhixin.com",
    "qbitai.com",
    "36kr.com",
    "linux.do",
    "60s.viki.moe",
    "weibo.com",
    "sina.com",
    "sohu.com",
    "163.com",
    "qq.com",
    "baidu.com",
)


def is_cn_domestic_url(url):
    """判断 URL 是否为中国国内站点（仅国内源在被拦截时自动走国内云隧道，海外源始终直连）。"""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return False
    if not host:
        return False
    return any(host == d or host.endswith(d) or host.endswith("." + d.lstrip(".")) for d in CN_DOMESTIC_DOMAINS)


def _fetch_via_proxy(url, headers, timeout, proxy_url):
    import requests
    import urllib3

    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    resp = requests.get(
        url,
        headers=headers,
        timeout=timeout,
        verify=False,
        proxies={"http": proxy_url, "https": proxy_url},
    )
    resp.raise_for_status()
    return resp.content


def fetch_url_bytes(
    url,
    headers=None,
    timeout=10,
    verify_ssl=True,
    prefer_cn_proxy=False,
    fallback_cn_proxy=True,
):
    """通用抓取辅助函数：支持国内云服务器 SOCKS5 隧道优先或拦截时自动兜底。"""
    req_headers = headers or {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        )
    }
    cn_proxy = os.environ.get("CN_PROXY_URL", "").strip()
    ssl_ctx = None if verify_ssl else ssl._create_unverified_context()

    if prefer_cn_proxy and cn_proxy:
        try:
            return _fetch_via_proxy(url, req_headers, timeout, cn_proxy)
        except Exception as proxy_err:
            # 隧道异常时自动降级直连，避免单点故障
            try:
                req = urllib.request.Request(url, headers=req_headers)
                return urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx).read()
            except Exception:
                raise proxy_err

    try:
        req = urllib.request.Request(url, headers=req_headers)
        return urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx).read()
    except Exception as direct_err:
        if fallback_cn_proxy and cn_proxy and is_cn_domestic_url(url):
            try:
                content = _fetch_via_proxy(url, req_headers, timeout, cn_proxy)
                print(f"[国内云隧道兜底成功] {url}")
                return content
            except Exception:
                pass
        raise direct_err


def parse_feed_with_cn_fallback(url, user_agent="Mozilla/5.0", timeout=10):
    """解析 RSS/Atom：直连失败或空结果且属于国内源时，自动通过国内云服务器隧道重试。"""
    import feedparser

    feed = feedparser.parse(url, agent=user_agent)
    status = getattr(feed, "status", 200)
    if feed.entries and status < 400:
        return feed

    cn_proxy = os.environ.get("CN_PROXY_URL", "").strip()
    if cn_proxy and is_cn_domestic_url(url):
        try:
            raw = _fetch_via_proxy(
                url,
                headers={
                    "User-Agent": user_agent,
                    "Accept": "application/rss+xml,application/xml,text/xml,*/*;q=0.8",
                    "Accept-Language": "zh-CN,zh;q=0.9",
                },
                timeout=timeout,
                proxy_url=cn_proxy,
            )
            retried = feedparser.parse(raw)
            if retried.entries:
                print(f"[国内云隧道RSS兜底成功] {url}")
                return retried
        except Exception as e:
            print(f"[国内云隧道RSS重试失败] {url}: {e}")
    return feed


def get_beijing_now():
    return datetime.now(BEIJING_TZ)


def call_llm_with_thinking(
    client,
    model,
    prompt,
    base_url="",
    temperature=0.3,
    thinking_max_tokens=32768,
    fallback_max_tokens=4096,
):
    """调用大模型（DeepSeek 开启思考模式），防止思考耗尽预算导致空白正文并自动兜底重试。"""
    is_deepseek = "deepseek.com" in (base_url or "")

    create_kwargs = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
        "max_tokens": thinking_max_tokens if is_deepseek else fallback_max_tokens,
    }
    if is_deepseek:
        create_kwargs["extra_body"] = {"thinking": {"type": "enabled"}}

    response = client.chat.completions.create(**create_kwargs)
    choice = response.choices[0]
    content = (choice.message.content or "").strip()
    reasoning = (getattr(choice.message, "reasoning_content", None) or "").strip()
    print(
        f"LLM 完成: finish_reason={choice.finish_reason}, "
        f"reasoning_chars={len(reasoning)}, content_chars={len(content)}"
    )

    if not content and is_deepseek:
        print("警告：思考模式返回正文为空，自动切换非思考模式重试...")
        retry_kwargs = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": temperature,
            "max_tokens": fallback_max_tokens,
            "extra_body": {"thinking": {"type": "disabled"}},
        }
        retry_resp = client.chat.completions.create(**retry_kwargs)
        content = (retry_resp.choices[0].message.content or "").strip()
        print(f"重试完成: content_chars={len(content)}")

    if not content:
        raise RuntimeError("大模型返回正文为空，已中止发送以避免空白邮件")

    return content


def _extract_domain(url):
    """提取干净的来源域名用于信息核查展示。"""
    try:
        host = urllib.parse.urlparse(url).netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        return host
    except Exception:
        return ""


def _strip_md_for_toc(text, keep_full=False):
    """清洗单条列表文本：含链接的新闻条目提炼精炼标题；无链接的总结/速记/素材条目保留完整正文。"""
    t = re.sub(r"\[([^\]]+)\]\(https?://[^\s)]+\)", "", text)
    t = re.sub(r"(?:链接|原文|Link)[:：]\s*https?://\S+", "", t)
    t = re.sub(r"https?://\S+", "", t)
    t = re.sub(r"^\[\d{2}-\d{2}(?:\s+\d{2}:\d{2})?\]\s*", "", t)
    t = re.sub(r"^\[[^\]]+\]\s*", "", t)
    t = t.replace("**", "").replace("`", "").strip(" ：:;；-—")

    if keep_full:
        return t

    # 新闻类条目：优先取冒号前的完整核心标题（75 字内不截断，确保 2 行内完整显示）；否则取第一句
    m = re.match(r"^([^：:。！？!?]{6,75})[：:]", t)
    if m and not re.fullmatch(r"【[^】]+】", m.group(1).strip()):
        return m.group(1).strip()
    first_sentence = re.split(r"[。！？!?]", t)[0].strip()
    if len(first_sentence) > 68:
        return first_sentence[:67].rstrip("，、；：") + "…"
    return first_sentence or t[:66]


def parse_digest_structure(md_text):
    """解析 Markdown 中的速读提示与分板块条目（全局 01/02/03 编号），用于目录长图与正文对齐。"""
    headline = ""
    sections = []
    current_sec = None
    global_idx = 0

    lines = md_text.splitlines()
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if not s:
            i += 1
            continue

        if s.startswith(">") and not headline:
            quote_parts = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                q = re.sub(r"^>+\s*", "", lines[i].strip())
                q = re.sub(r"^(?:本周)?速读提示[:：]\s*", "", q).replace("**", "").strip()
                if q:
                    quote_parts.append(q)
                i += 1
            if quote_parts:
                headline = " ".join(quote_parts)
            continue

        h_match = re.match(r"^#{1,2}\s+(.+)$", s)
        cn_match = re.match(r"^([一二三四五六七八九十]+、.+)$", s)
        if h_match or cn_match:
            raw_title = (h_match.group(1) if h_match else cn_match.group(1)).strip()
            clean_title = re.sub(r"^[一二三四五六七八九十]+、\s*", "", raw_title)
            clean_title = re.sub(r"^[🏆📂📈📝🗓️🤖🏛️✨🔥📌]+\s*", "", clean_title)
            clean_title = re.sub(r"[（(].*?[）)]", "", clean_title).strip()
            current_sec = {"title": clean_title or raw_title, "items": []}
            sections.append(current_sec)
            i += 1
            continue

        ol_match = re.match(r"^\d+[.、]\s+(.+)$", s)
        ul_match = re.match(r"^[-*•]\s+(.+)$", s)
        if ol_match or ul_match:
            body = ol_match.group(1) if ol_match else ul_match.group(1)
            i += 1
            while i < len(lines):
                nxt = lines[i]
                nxt_s = nxt.strip()
                if (
                    nxt_s
                    and (nxt.startswith("  ") or nxt_s.startswith("http") or nxt_s.startswith("链接"))
                    and not re.match(r"^(\d+[.、]|[-*•#>|])", nxt_s)
                ):
                    body += " " + nxt_s
                    i += 1
                else:
                    break
            if current_sec is None:
                current_sec = {"title": "今日重点", "items": []}
                sections.append(current_sec)
            global_idx += 1
            # 不含链接的条目（如行测速记、申论素材、风向总结、追星贴士）在长图中直接完整展示，不做简写截断
            has_link = bool(re.search(r"https?://", body))
            is_summary_sec = any(
                kw in current_sec["title"]
                for kw in ("速记", "素材", "申论", "考点", "风向", "贴士", "趋势", "建议", "行程")
            )
            toc_text = _strip_md_for_toc(body, keep_full=(not has_link or is_summary_sec))
            current_sec["items"].append((f"{global_idx:02d}", toc_text))
            continue

        i += 1

    non_empty_sections = [sec for sec in sections if sec["items"]]
    if not headline and non_empty_sections:
        headline = non_empty_sections[0]["items"][0][1]
    return headline, non_empty_sections, global_idx


def build_poster_html(
    md_text,
    badge_text="AI早报",
    poster_title="AI日报",
    accent_color="#2563eb",
    bg_gradient="linear-gradient(180deg, #dcf2f8 0%, #eef7fb 50%, #f4f9fc 100%)",
    date_obj=None,
):
    """构建小黑盒风「报纸封面头图 + 淡青色圆角今日目录卡片」HTML，用于 Playwright 2x 高清截图。"""
    now = date_obj or get_beijing_now()
    weekday = WEEKDAYS_CN[now.weekday()]
    date_banner = f"{now.strftime('%y')}年{now.month}月{now.day}日 {weekday} {poster_title}"
    short_date = f"{now.month}月{now.day}日"

    headline, sections, total_items = parse_digest_structure(md_text)
    if not sections:
        return None

    cards_html = []
    for sec in sections:
        rows = []
        for num, item_text in sec["items"]:
            escaped_text = html.escape(item_text)
            escaped_text = re.sub(
                r"^(【[^】]+】\s*[:：]?)",
                r'<strong style="color:#0f172a;font-weight:700;">\1</strong>',
                escaped_text,
            )
            rows.append(
                f'<div class="toc-row">'
                f'<span class="toc-num">{num}</span>'
                f'<span class="toc-text">{escaped_text}</span>'
                f"</div>"
            )
        cards_html.append(
            f'<div class="sec-card">'
            f'<div class="sec-title">{html.escape(sec["title"])}</div>'
            f'{"".join(rows)}'
            f"</div>"
        )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Noto+Sans+SC:wght@400;500;700;900&display=swap" rel="stylesheet">
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: 600px;
    background: #ffffff;
    font-family: "Noto Sans SC", "Noto Sans CJK SC", "PingFang SC", "Microsoft YaHei", sans-serif;
    -webkit-font-smoothing: antialiased;
  }}
  .poster-root {{
    width: 600px;
    overflow: hidden;
    background: {bg_gradient};
  }}
  .cover {{
    padding: 26px 28px 24px 28px;
    background:
      radial-gradient(circle at 92% 18%, rgba(0,0,0,0.03) 0%, transparent 45%),
      linear-gradient(135deg, #f7f4ee 0%, #efeae0 100%);
    border-bottom: 2px solid rgba(15, 23, 42, 0.08);
  }}
  .cover-top {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 16px;
  }}
  .cover-badge {{
    display: inline-block;
    background: {accent_color};
    color: #ffffff;
    font-size: 20px;
    font-weight: 800;
    padding: 5px 16px;
    border-radius: 6px;
    letter-spacing: 1px;
    box-shadow: 0 3px 8px rgba(0,0,0,0.12);
  }}
  .cover-date {{
    font-size: 20px;
    font-weight: 800;
    color: #1e293b;
  }}
  .cover-headline {{
    font-size: 14.5px;
    font-weight: 500;
    line-height: 1.72;
    color: #1e293b;
    padding: 12px 15px;
    background: rgba(255, 255, 255, 0.82);
    border-left: 4px solid {accent_color};
    border-radius: 0 10px 10px 0;
  }}
  .cover-headline-label {{
    font-weight: 800;
    color: {accent_color};
  }}
  .toc-wrap {{
    padding: 22px 24px 24px 24px;
  }}
  .toc-kicker {{
    font-size: 13px;
    font-weight: 700;
    color: {accent_color};
    margin-bottom: 6px;
    display: flex;
    align-items: center;
    gap: 6px;
  }}
  .toc-dot {{
    display: inline-block;
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: {accent_color};
  }}
  .toc-main-title {{
    font-size: 26px;
    font-weight: 900;
    color: #0f172a;
    line-height: 1.25;
  }}
  .toc-meta {{
    font-size: 13px;
    font-weight: 600;
    color: #475569;
    margin: 6px 0 18px 0;
  }}
  .sec-card {{
    background: #ffffff;
    border-radius: 14px;
    padding: 16px 18px;
    margin-bottom: 14px;
    box-shadow: 0 4px 14px rgba(15, 23, 42, 0.06);
  }}
  .sec-title {{
    font-size: 17px;
    font-weight: 800;
    color: {accent_color};
    margin-bottom: 10px;
    padding-bottom: 6px;
    border-bottom: 1px solid #f1f5f9;
  }}
  .toc-row {{
    display: flex;
    align-items: baseline;
    gap: 10px;
    margin-bottom: 8px;
    line-height: 1.5;
  }}
  .toc-row:last-child {{
    margin-bottom: 0;
  }}
  .toc-num {{
    font-size: 14px;
    font-weight: 800;
    color: {accent_color};
    min-width: 22px;
    font-variant-numeric: tabular-nums;
  }}
  .toc-text {{
    font-size: 14px;
    font-weight: 500;
    color: #1e293b;
  }}
  .poster-footer {{
    margin-top: 8px;
    display: flex;
    justify-content: space-between;
    font-size: 12px;
    color: #64748b;
  }}
</style>
</head>
<body>
  <div class="poster-root" id="poster">
    <div class="cover">
      <div class="cover-top">
        <span class="cover-badge">{html.escape(badge_text)}</span>
        <span class="cover-date">{html.escape(short_date)}</span>
      </div>
      <div class="cover-headline"><span class="cover-headline-label">速读提示：</span>{html.escape(headline)}</div>
    </div>
    <div class="toc-wrap">
      <div class="toc-kicker"><span class="toc-dot"></span>今日目录</div>
      <div class="toc-main-title">{html.escape(date_banner)}</div>
      <div class="toc-meta">共 {total_items} 条 · {len(sections)} 个板块 · 对应下方编号可直达原文核查</div>
      {"".join(cards_html)}
      <div class="poster-footer">
        <span>下滑邮件按编号查看详情与原始出处链接</span>
        <span>智能情报助手</span>
      </div>
    </div>
  </div>
</body>
</html>"""


def build_weekly_poster_html(
    md_text,
    badge_text="AI周刊",
    poster_title="AI 行业每周复盘",
    date_range="",
    daily_counts=None,
    section_counts=None,
    accent_color="#2563eb",
    cover_gradient="linear-gradient(135deg, #0f172a 0%, #1e3a8a 100%)",
    pill_bg="#38bdf8",
    pill_color="#0f172a",
    date_obj=None,
):
    """构建专属「深邃杂志周刊风」2x 高清长图（与每日晨报同家族但视觉更有重量感：深色封面 + KPI + 迷你图表 + TOP 1/2/3 重点榜）。"""
    now = date_obj or get_beijing_now()
    week_num = now.isocalendar()[1]
    period_label = date_range or f"{now.strftime('%Y')}年第{week_num}周"

    headline, sections, _ = parse_digest_structure(md_text)
    daily_counts = daily_counts or []
    section_counts = section_counts or {}

    total_days = len(daily_counts)
    total_items = sum(c for _, c in daily_counts)
    top_sec = (
        max(section_counts.items(), key=lambda kv: kv[1])[0]
        if section_counts
        else "综合热点"
    )
    if len(top_sec) > 8:
        top_sec = top_sec[:8] + "…"

    # 迷你每日趋势柱状图（竖柱，杂志感强）
    max_day = max((c for _, c in daily_counts), default=1) or 1
    mini_cols = []
    for d_str, cnt in daily_counts[-7:]:
        h_px = max(10, int(round(cnt / max_day * 48))) if cnt > 0 else 6
        mini_cols.append(
            f'<div class="bar-col">'
            f'<div class="bar-val">{cnt}</div>'
            f'<div class="bar-track"><div class="bar-fill" style="height:{h_px}px;"></div></div>'
            f'<div class="bar-lbl">{d_str[5:]}</div>'
            f"</div>"
        )
    chart_block = (
        f'<div class="chart-card">'
        f'<div class="card-kicker">📊 本周资讯热度曲线（日均收录条数）</div>'
        f'<div class="bar-chart">{"".join(mini_cols)}</div>'
        f"</div>"
        if mini_cols
        else ""
    )

    # 提取 TOP 榜与洞察板块（跳过宽表格，保留最抓眼球的重点事件与核心结论）
    sec_cards = []
    for sec_idx, sec in enumerate(sections):
        is_top_sec = sec_idx == 0 or "TOP" in sec["title"].upper() or "核心事件" in sec["title"]
        rows = []
        for idx_in_sec, (num, item_text) in enumerate(sec["items"][:8], 1):
            escaped = html.escape(item_text)
            escaped = re.sub(
                r"^(【[^】]+】\s*[:：]?)",
                r'<strong style="color:#0f172a;font-weight:700;">\1</strong>',
                escaped,
            )
            if is_top_sec and idx_in_sec <= 3:
                medal_colors = {1: "#f59e0b", 2: "#64748b", 3: "#b45309"}
                badge = (
                    f'<span class="top-medal" style="background:{medal_colors[idx_in_sec]};">'
                    f"TOP {idx_in_sec}</span>"
                )
            else:
                badge = f'<span class="wk-num">{num}</span>'
            rows.append(
                f'<div class="wk-row">{badge}<span class="wk-text">{escaped}</span></div>'
            )

        icon = "🏆" if is_top_sec else "💡"
        sec_cards.append(
            f'<div class="wk-card">'
            f'<div class="wk-card-title">{icon} {html.escape(sec["title"])}</div>'
            f'{"".join(rows)}'
            f"</div>"
        )

    if not sec_cards and not chart_block:
        return None

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Noto+Sans+SC:wght@400;500;700;900&display=swap" rel="stylesheet">
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: 600px;
    background: #ffffff;
    font-family: "Noto Sans SC", "Noto Sans CJK SC", "PingFang SC", "Microsoft YaHei", sans-serif;
    -webkit-font-smoothing: antialiased;
  }}
  .poster-root {{
    width: 600px;
    background: #f1f5f9;
    overflow: hidden;
  }}
  .mag-cover {{
    background: {cover_gradient};
    color: #ffffff;
    padding: 28px 28px 24px 28px;
  }}
  .mag-top {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 16px;
  }}
  .mag-pill {{
    display: inline-block;
    background: {pill_bg};
    color: {pill_color};
    font-size: 13px;
    font-weight: 900;
    padding: 4px 12px;
    border-radius: 20px;
    letter-spacing: 0.8px;
  }}
  .mag-period {{
    font-size: 13px;
    font-weight: 600;
    opacity: 0.88;
  }}
  .mag-title {{
    font-size: 26px;
    font-weight: 900;
    line-height: 1.3;
    margin-bottom: 10px;
  }}
  .mag-headline {{
    font-size: 14px;
    line-height: 1.6;
    color: rgba(255,255,255,0.9);
    padding: 10px 14px;
    background: rgba(255,255,255,0.1);
    border-left: 3px solid {pill_bg};
    border-radius: 0 8px 8px 0;
    margin-bottom: 18px;
  }}
  .kpi-grid {{
    display: flex;
    gap: 10px;
  }}
  .kpi-box {{
    flex: 1;
    background: rgba(255,255,255,0.12);
    border: 1px solid rgba(255,255,255,0.18);
    border-radius: 10px;
    padding: 10px 8px;
    text-align: center;
  }}
  .kpi-num {{
    font-size: 18px;
    font-weight: 900;
    color: #ffffff;
  }}
  .kpi-lbl {{
    font-size: 11px;
    color: rgba(255,255,255,0.78);
    margin-top: 2px;
  }}
  .mag-body {{
    padding: 20px 22px 22px 22px;
  }}
  .chart-card, .wk-card {{
    background: #ffffff;
    border-radius: 14px;
    padding: 16px 18px;
    margin-bottom: 14px;
    box-shadow: 0 4px 14px rgba(15, 23, 42, 0.06);
  }}
  .card-kicker, .wk-card-title {{
    font-size: 15px;
    font-weight: 800;
    color: #0f172a;
    margin-bottom: 12px;
    padding-bottom: 8px;
    border-bottom: 1px solid #f1f5f9;
  }}
  .bar-chart {{
    display: flex;
    align-items: flex-end;
    justify-content: space-between;
    gap: 8px;
    padding-top: 4px;
  }}
  .bar-col {{
    flex: 1;
    display: flex;
    flex-direction: column;
    align-items: center;
  }}
  .bar-val {{
    font-size: 11px;
    font-weight: 700;
    color: {accent_color};
    margin-bottom: 4px;
  }}
  .bar-track {{
    width: 24px;
    height: 52px;
    background: #f1f5f9;
    border-radius: 6px;
    display: flex;
    align-items: flex-end;
    overflow: hidden;
  }}
  .bar-fill {{
    width: 100%;
    background: {accent_color};
    border-radius: 6px;
  }}
  .bar-lbl {{
    font-size: 11px;
    color: #64748b;
    margin-top: 5px;
  }}
  .wk-row {{
    display: flex;
    align-items: baseline;
    gap: 10px;
    margin-bottom: 9px;
    line-height: 1.55;
  }}
  .wk-row:last-child {{
    margin-bottom: 0;
  }}
  .top-medal {{
    display: inline-block;
    color: #ffffff;
    font-size: 10px;
    font-weight: 900;
    padding: 2px 6px;
    border-radius: 5px;
    white-space: nowrap;
    flex-shrink: 0;
  }}
  .wk-num {{
    font-size: 13px;
    font-weight: 800;
    color: {accent_color};
    min-width: 22px;
    flex-shrink: 0;
  }}
  .wk-text {{
    font-size: 13.5px;
    color: #1e293b;
  }}
  .mag-footer {{
    display: flex;
    justify-content: space-between;
    font-size: 11.5px;
    color: #64748b;
    padding-top: 4px;
  }}
</style>
</head>
<body>
  <div class="poster-root" id="poster">
    <div class="mag-cover">
      <div class="mag-top">
        <span class="mag-pill">WEEKLY · {html.escape(badge_text)}</span>
        <span class="mag-period">第 {week_num} 周 · {html.escape(period_label)}</span>
      </div>
      <div class="mag-title">{html.escape(poster_title)}</div>
      {f'<div class="mag-headline">{html.escape(headline)}</div>' if headline else ''}
      <div class="kpi-grid">
        <div class="kpi-box"><div class="kpi-num">{total_days} 天</div><div class="kpi-lbl">本周归档</div></div>
        <div class="kpi-box"><div class="kpi-num">{total_items} 条</div><div class="kpi-lbl">累计精选</div></div>
        <div class="kpi-box"><div class="kpi-num" style="font-size:14px;padding-top:3px;">{html.escape(top_sec)}</div><div class="kpi-lbl">最热焦点</div></div>
      </div>
    </div>
    <div class="mag-body">
      {chart_block}
      {"".join(sec_cards)}
      <div class="mag-footer">
        <span>下滑邮件查看完整速查索引表与原始链接</span>
        <span>智能情报周刊</span>
      </div>
    </div>
  </div>
</body>
</html>"""


def render_poster_png(poster_html):
    """使用免费开源 Playwright Chromium 将目录卡片渲染为 2x 高清 PNG 字节流；未安装时优雅跳过。"""
    if not poster_html:
        return None
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("提示：未安装 playwright，跳过长图生成（仍正常发送 HTML 邮件）。")
        return None

    try:
        with sync_playwright() as p:
            try:
                # 优先复用 GitHub Ubuntu Runner 预装的 Chrome，免去下载 150MB Chromium
                browser = p.chromium.launch(channel="chrome")
            except Exception:
                browser = p.chromium.launch()
            page = browser.new_page(
                viewport={"width": 600, "height": 900},
                device_scale_factor=2,
            )
            page.set_content(poster_html, wait_until="networkidle", timeout=15000)
            try:
                page.evaluate("() => document.fonts.ready")
            except Exception:
                pass
            png_bytes = page.locator("#poster").screenshot(type="png", timeout=15000)
            browser.close()
            print(f"今日目录长图生成成功: {len(png_bytes) // 1024} KB")
            return png_bytes
    except Exception as e:
        print(f"警告：目录长图渲染失败，已自动降级为纯 HTML 邮件: {e}")
        return None


def _format_inline_md(text, accent_color):
    """处理行内 Markdown：转义 HTML、加粗、行内代码、时间徽章、带来源域名的可核查原文链接。"""
    tokens = []

    def _stash(html_snippet):
        idx = len(tokens)
        tokens.append(html_snippet)
        return f"@@TOKEN_{idx}@@"

    def _make_link_badge(url, custom_label=None):
        clean_url = url.strip().rstrip(".,;。)）]】")
        domain = _extract_domain(clean_url)
        label = custom_label or "查看原文"
        if domain and domain not in label:
            display = f"{label} · {domain}"
        else:
            display = label
        return _stash(
            f' <a href="{html.escape(clean_url, quote=True)}" target="_blank" '
            f'style="display:inline-block;padding:1px 8px;margin-left:4px;font-size:12px;'
            f'color:{accent_color};background-color:#f1f5f9;border:1px solid #cbd5e1;'
            f'border-radius:10px;text-decoration:none;white-space:nowrap;">'
            f"{html.escape(display)} ↗</a>"
        )

    def _replace_md_link(m):
        label = m.group(1).strip()
        url = m.group(2).strip()
        return _make_link_badge(url, custom_label=label or "查看原文")

    text = re.sub(r"\[([^\]]+)\]\((https?://[^\s)]+)\)", _replace_md_link, text)
    text = re.sub(
        r"(?:链接|原文|Link)[:：]\s*(https?://\S+)",
        lambda m: _make_link_badge(m.group(1)),
        text,
    )
    text = re.sub(r"(https?://\S+)", lambda m: _make_link_badge(m.group(1)), text)

    escaped = html.escape(text)

    escaped = re.sub(
        r"\[(\d{2}-\d{2}(?:\s+\d{2}:\d{2})?|热搜[^\]]*)\]",
        r'<span style="display:inline-block;padding:1px 6px;margin-right:6px;'
        r'font-size:11px;font-weight:600;color:#475569;background-color:#e2e8f0;'
        r'border-radius:4px;vertical-align:middle;">\1</span>',
        escaped,
    )
    escaped = re.sub(
        r"\*\*(.+?)\*\*",
        r'<strong style="color:#0f172a;font-weight:700;">\1</strong>',
        escaped,
    )
    escaped = re.sub(
        r"`([^`]+)`",
        r'<code style="padding:1px 5px;font-size:12px;background:#f1f5f9;'
        r'border-radius:4px;color:#0f172a;font-family:Consolas,monospace;">\1</code>',
        escaped,
    )

    for idx, snippet in enumerate(tokens):
        escaped = escaped.replace(f"@@TOKEN_{idx}@@", snippet)

    return escaped


def _render_table(table_lines, accent_color):
    rows = []
    for line in table_lines:
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        rows.append(cells)

    if len(rows) < 2:
        return ""

    header = rows[0]
    body_rows = [
        r for r in rows[1:] if not all(re.fullmatch(r"[:\-\s]+", c or "-") for c in r)
    ]

    ths = "".join(
        f'<th style="padding:8px 10px;text-align:left;font-size:13px;'
        f'background-color:#f8fafc;color:#334155;border-bottom:2px solid {accent_color};'
        f'font-weight:700;">{_format_inline_md(c, accent_color)}</th>'
        for c in header
    )
    trs = []
    for idx, r in enumerate(body_rows):
        bg = "#ffffff" if idx % 2 == 0 else "#f8fafc"
        tds = "".join(
            f'<td style="padding:8px 10px;font-size:13px;color:#334155;'
            f'border-bottom:1px solid #e2e8f0;vertical-align:top;">'
            f'{_format_inline_md(c, accent_color)}</td>'
            for c in r
        )
        trs.append(f'<tr style="background-color:{bg};">{tds}</tr>')

    return (
        '<table width="100%" cellpadding="0" cellspacing="0" '
        'style="border-collapse:collapse;margin:12px 0 18px 0;border:1px solid #e2e8f0;'
        'border-radius:8px;overflow:hidden;">'
        f'<thead><tr>{ths}</tr></thead><tbody>{"".join(trs)}</tbody></table>'
    )


POSTER_FULL_SECTION_KWS = ("速记", "素材", "申论", "考点", "风向", "贴士", "趋势", "建议")


def _is_poster_full_section(heading_text):
    return any(kw in (heading_text or "") for kw in POSTER_FULL_SECTION_KWS)


def render_markdown_to_html(
    md_text,
    title,
    subtitle="",
    accent_color="#2563eb",
    header_emoji="📰",
    extra_top_html="",
    has_poster=False,
    header_bg=None,
    poster_caption=None,
):
    """将 Markdown 转为小黑盒风卡片式 HTML（全局 01/02/03 编号与目录长图一一对应，便于核查）。"""
    lines = md_text.splitlines()
    blocks = []
    global_idx = 0
    skipped_cover_quote = False
    skip_section = False
    i = 0

    while i < len(lines):
        raw = lines[i].rstrip()
        stripped = raw.strip()

        if not stripped:
            i += 1
            continue

        if re.fullmatch(r"[-*_]{3,}", stripped):
            if not skip_section:
                blocks.append(
                    '<hr style="border:none;border-top:1px solid #e2e8f0;margin:18px 0;">'
                )
            i += 1
            continue

        if stripped.startswith("|") and "|" in stripped[1:]:
            table_lines = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                table_lines.append(lines[i].strip())
                i += 1
            blocks.append(_render_table(table_lines, accent_color))
            continue

        if stripped.startswith(">"):
            quote_lines = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                quote_lines.append(lines[i].strip().lstrip(">").strip())
                i += 1
            # 顶部高清长图已完整展示开头速读提示，下方 HTML 正文不再重复渲染同一块
            if has_poster and not skipped_cover_quote:
                skipped_cover_quote = True
                continue
            if skip_section:
                continue
            quote_html = "<br>".join(
                _format_inline_md(ql, accent_color) for ql in quote_lines if ql
            )
            blocks.append(
                f'<div style="margin:0 0 18px 0;padding:14px 16px;'
                f'background-color:#f8fafc;border-left:4px solid {accent_color};'
                f'border-radius:0 10px 10px 0;font-size:14px;line-height:1.7;color:#1e293b;">'
                f"{quote_html}</div>"
            )
            continue

        h_match = re.match(r"^(#{1,3})\s+(.+)$", stripped)
        cn_h_match = re.match(r"^([一二三四五六七八九十]+、.+)$", stripped)
        if h_match:
            level = len(h_match.group(1))
            raw_heading = h_match.group(2).strip()
            # 顶部高清长图已完整展示的纯总结/背诵/素材类板块，下方正文不再重复渲染
            skip_section = bool(has_poster and _is_poster_full_section(raw_heading))
            if skip_section:
                i += 1
                continue
            text = _format_inline_md(raw_heading, accent_color)
            if level == 1:
                blocks.append(
                    f'<h2 style="margin:20px 0 12px 0;font-size:18px;font-weight:700;'
                    f'color:#0f172a;border-bottom:2px solid {accent_color};padding-bottom:6px;">'
                    f"{text}</h2>"
                )
            elif level == 2:
                blocks.append(
                    f'<h3 style="margin:22px 0 12px 0;padding:9px 14px;font-size:16px;'
                    f'font-weight:800;color:{accent_color};background-color:#f8fafc;'
                    f'border-left:4px solid {accent_color};border-radius:6px;">{text}</h3>'
                )
            else:
                blocks.append(
                    f'<h4 style="margin:14px 0 8px 0;font-size:14px;font-weight:700;'
                    f'color:{accent_color};">{text}</h4>'
                )
            i += 1
            continue
        if cn_h_match:
            raw_heading = cn_h_match.group(1).strip()
            skip_section = bool(has_poster and _is_poster_full_section(raw_heading))
            if skip_section:
                i += 1
                continue
            text = _format_inline_md(raw_heading, accent_color)
            blocks.append(
                f'<h3 style="margin:22px 0 12px 0;padding:9px 14px;font-size:16px;'
                f'font-weight:800;color:{accent_color};background-color:#f8fafc;'
                f'border-left:4px solid {accent_color};border-radius:6px;">{text}</h3>'
            )
            i += 1
            continue

        ol_match = re.match(r"^(\d+)[.、]\s+(.+)$", stripped)
        ul_match = re.match(r"^[-*•]\s+(.+)$", stripped)
        if ol_match or ul_match:
            items_html = []
            while i < len(lines):
                cur = lines[i].strip()
                m_ol = re.match(r"^(\d+)[.、]\s+(.+)$", cur)
                m_ul = re.match(r"^[-*•]\s+(.+)$", cur)
                if not m_ol and not m_ul:
                    break
                global_idx += 1
                num_label = f"{global_idx:02d}"
                badge = (
                    f'<span style="display:inline-block;min-width:24px;height:20px;'
                    f'line-height:20px;text-align:center;font-size:11px;font-weight:800;'
                    f'color:#ffffff;background-color:{accent_color};border-radius:6px;'
                    f'margin-right:8px;vertical-align:middle;">{num_label}</span>'
                )
                body_text = m_ol.group(2) if m_ol else m_ul.group(1)
                i += 1
                while i < len(lines):
                    nxt = lines[i]
                    nxt_s = nxt.strip()
                    if (
                        nxt_s
                        and (nxt.startswith("  ") or nxt_s.startswith("http") or nxt_s.startswith("链接"))
                        and not re.match(r"^(\d+[.、]|[-*•#>|])", nxt_s)
                    ):
                        body_text += " " + nxt_s
                        i += 1
                    else:
                        break
                if not skip_section:
                    items_html.append(
                        f'<div style="padding:11px 14px;margin-bottom:9px;background-color:#ffffff;'
                        f'border:1px solid #e2e8f0;border-radius:10px;font-size:14px;'
                        f'line-height:1.68;color:#1e293b;">'
                        f'{badge}<span>{_format_inline_md(body_text, accent_color)}</span></div>'
                    )
            if items_html:
                blocks.append("".join(items_html))
            continue

        if not skip_section:
            blocks.append(
                f'<p style="margin:0 0 12px 0;font-size:14px;line-height:1.7;color:#334155;">'
                f'{_format_inline_md(stripped, accent_color)}</p>'
            )
        i += 1

    caption_text = (
        poster_caption
        or "👆 长按或右键可保存「今日目录」长图 · 下方详情与上方 01/02/03 编号一一对应，附原文域名便于核查"
    )
    poster_block = (
        '<div style="margin:0 0 20px 0;text-align:center;">'
        '<img src="cid:daily_poster" alt="信息汇总长图" '
        'style="width:100%;max-width:600px;height:auto;border-radius:12px;'
        'border:1px solid #e2e8f0;display:block;margin:0 auto;">'
        '<div style="margin-top:6px;font-size:12px;color:#64748b;">'
        f"{html.escape(caption_text)}"
        "</div></div>"
        if has_poster
        else ""
    )

    body_html = "\n".join(blocks)
    safe_title = html.escape(title)
    safe_subtitle = html.escape(subtitle)
    header_style = f"background:{header_bg};" if header_bg else f"background-color:{accent_color};"

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"></head>
<body style="margin:0;padding:0;background-color:#eef6fa;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;">
  <table width="100%" cellpadding="0" cellspacing="0" style="background-color:#eef6fa;padding:20px 10px;">
    <tr>
      <td align="center">
        <table width="100%" cellpadding="0" cellspacing="0" style="max-width:720px;background-color:#ffffff;border-radius:14px;overflow:hidden;border:1px solid #dbeafe;">
          <tr>
            <td style="{header_style}padding:22px 26px;color:#ffffff;">
              <div style="font-size:21px;font-weight:800;line-height:1.35;">{header_emoji} {safe_title}</div>
              {f'<div style="margin-top:6px;font-size:13px;opacity:0.92;">{safe_subtitle}</div>' if safe_subtitle else ''}
            </td>
          </tr>
          <tr>
            <td style="padding:22px 24px 12px 24px;">
              {extra_top_html}
              {poster_block}
              {body_html}
            </td>
          </tr>
          <tr>
            <td style="padding:14px 24px 18px 24px;background-color:#f8fafc;border-top:1px solid #e2e8f0;font-size:12px;color:#94a3b8;text-align:center;">
              由智能情报助手自动整理 · 每条均附来源域名与直达链接，方便快速核查溯源
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


def send_html_email(
    subject,
    sender_name,
    md_content,
    receivers_raw,
    accent_color="#2563eb",
    header_emoji="📰",
    subtitle="",
    extra_top_html="",
    enable_poster=True,
    poster_badge="每日早报",
    poster_title="每日情报",
    poster_bg_gradient="linear-gradient(180deg, #dcf2f8 0%, #eef7fb 50%, #f4f9fc 100%)",
    poster_html_override=None,
    header_bg=None,
    poster_caption=None,
):
    """独立逐个发送「方案A+B」邮件：内嵌 2x 高清长图 + 编号对齐的可核查 HTML 详情卡片。"""
    if not md_content or not md_content.strip():
        raise ValueError("邮件正文为空，拒绝发送")

    smtp_server = os.environ["SMTP_SERVER"]
    smtp_port = int(os.environ.get("SMTP_PORT") or 465)
    sender = os.environ["EMAIL_SENDER"]
    password = os.environ["EMAIL_PASSWORD"]

    receivers = [
        r.strip() for r in re.split(r"[,，;；、\s]+", receivers_raw or "") if r.strip()
    ]
    if not receivers:
        raise ValueError("未配置有效的收件邮箱")

    poster_png = None
    if enable_poster:
        poster_html = poster_html_override or build_poster_html(
            md_content,
            badge_text=poster_badge,
            poster_title=poster_title,
            accent_color=accent_color,
            bg_gradient=poster_bg_gradient,
        )
        poster_png = render_poster_png(poster_html)

    html_content = render_markdown_to_html(
        md_content,
        title=subject,
        subtitle=subtitle,
        accent_color=accent_color,
        header_emoji=header_emoji,
        extra_top_html=extra_top_html,
        has_poster=bool(poster_png),
        header_bg=header_bg,
        poster_caption=poster_caption,
    )

    date_tag = get_beijing_now().strftime("%Y-%m-%d")
    failed = []
    with smtplib.SMTP_SSL(smtp_server, smtp_port) as server:
        server.login(sender, password)
        for receiver in receivers:
            try:
                root = MIMEMultipart("related")
                root["From"] = formataddr((str(Header(sender_name, "utf-8")), sender))
                root["To"] = receiver
                root["Subject"] = Header(subject, "utf-8")

                alt = MIMEMultipart("alternative")
                alt.attach(MIMEText(md_content, "plain", "utf-8"))
                alt.attach(MIMEText(html_content, "html", "utf-8"))
                root.attach(alt)

                if poster_png:
                    img = MIMEImage(poster_png, _subtype="png")
                    img.add_header("Content-ID", "<daily_poster>")
                    img.add_header(
                        "Content-Disposition",
                        "inline",
                        filename=f"digest_{date_tag}.png",
                    )
                    root.attach(img)

                server.sendmail(sender, [receiver], root.as_string())
                print(f"发送成功 -> {receiver}")
            except Exception as e:
                print(f"发送失败 -> {receiver}: {e}")
                failed.append(receiver)

    if len(failed) == len(receivers):
        raise RuntimeError(f"所有收件邮箱均发送失败: {failed}")
    print(f"邮件发送完成：成功 {len(receivers) - len(failed)} 个，失败 {len(failed)} 个。")


def save_daily_archive(category, md_content, date_str=None):
    """将每日已发送的公开日报归档到 archive/<category>/<YYYY-MM-DD>.md，供每周总结与检索。"""
    if not md_content or not md_content.strip():
        return None
    date_str = date_str or get_beijing_now().strftime("%Y-%m-%d")
    target_dir = ARCHIVE_ROOT / category
    target_dir.mkdir(parents=True, exist_ok=True)
    target_file = target_dir / f"{date_str}.md"
    target_file.write_text(md_content.strip() + "\n", encoding="utf-8")
    print(f"已归档日报: {target_file}")
    return target_file


def load_weekly_archives(category, days=7):
    """读取指定类别过去 N 天的归档日报（按日期升序）。"""
    target_dir = ARCHIVE_ROOT / category
    if not target_dir.exists():
        return []

    today = get_beijing_now().date()
    cutoff = today - timedelta(days=days - 1)
    records = []
    for path in sorted(target_dir.glob("*.md")):
        try:
            d = datetime.strptime(path.stem, "%Y-%m-%d").date()
        except ValueError:
            continue
        if cutoff <= d <= today:
            text = path.read_text(encoding="utf-8").strip()
            if text:
                records.append((path.stem, text))
    return records


def build_weekly_charts_html(daily_counts, section_counts, accent_color="#2563eb"):
    """生成纯 HTML/CSS + 图标的可视化周报数据面板（KPI 卡片 + 每日柱状图 + 板块分布条形图）。"""
    total_days = len(daily_counts)
    total_items = sum(c for _, c in daily_counts)
    top_section = (
        max(section_counts.items(), key=lambda kv: kv[1])[0]
        if section_counts
        else "综合动态"
    )
    if len(top_section) > 10:
        top_section = top_section[:10] + "…"

    kpi_html = f"""
    <table width="100%" cellpadding="0" cellspacing="0" style="margin-bottom:18px;border-collapse:separate;border-spacing:8px 0;">
      <tr>
        <td width="33%" style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:12px 10px;text-align:center;">
          <div style="font-size:20px;line-height:1;">📅</div>
          <div style="font-size:22px;font-weight:700;color:{accent_color};margin-top:4px;">{total_days} 天</div>
          <div style="font-size:12px;color:#64748b;margin-top:2px;">本周归档天数</div>
        </td>
        <td width="33%" style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:12px 10px;text-align:center;">
          <div style="font-size:20px;line-height:1;">📌</div>
          <div style="font-size:22px;font-weight:700;color:{accent_color};margin-top:4px;">{total_items} 条</div>
          <div style="font-size:12px;color:#64748b;margin-top:2px;">累计精选资讯</div>
        </td>
        <td width="33%" style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:12px 10px;text-align:center;">
          <div style="font-size:20px;line-height:1;">🔥</div>
          <div style="font-size:15px;font-weight:700;color:{accent_color};margin-top:8px;">{html.escape(top_section)}</div>
          <div style="font-size:12px;color:#64748b;margin-top:4px;">本周最热板块</div>
        </td>
      </tr>
    </table>
    """

    max_day = max((c for _, c in daily_counts), default=1) or 1
    day_bars = []
    for date_str, count in daily_counts:
        pct = max(8, int(round(count / max_day * 100))) if count > 0 else 4
        short_date = date_str[5:]
        day_bars.append(
            f'<tr>'
            f'<td width="56" style="padding:4px 6px 4px 0;font-size:12px;color:#475569;white-space:nowrap;">{short_date}</td>'
            f'<td style="padding:4px 0;">'
            f'  <div style="background:#e2e8f0;border-radius:6px;height:14px;width:100%;overflow:hidden;">'
            f'    <div style="background:{accent_color};height:14px;width:{pct}%;border-radius:6px;"></div>'
            f'  </div>'
            f'</td>'
            f'<td width="46" style="padding:4px 0 4px 8px;font-size:12px;font-weight:700;color:#0f172a;text-align:right;white-space:nowrap;">{count} 条</td>'
            f'</tr>'
        )

    daily_chart_html = (
        '<div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:10px;padding:14px 16px;margin-bottom:16px;">'
        '<div style="font-size:14px;font-weight:700;color:#0f172a;margin-bottom:10px;">📊 本周每日资讯量分布</div>'
        f'<table width="100%" cellpadding="0" cellspacing="0">{"".join(day_bars)}</table>'
        '</div>'
        if day_bars
        else ""
    )

    sec_bars = []
    if section_counts:
        total_sec = sum(section_counts.values()) or 1
        palette = [accent_color, "#0ea5e9", "#10b981", "#f59e0b", "#8b5cf6"]
        for idx, (sec_name, cnt) in enumerate(
            sorted(section_counts.items(), key=lambda kv: kv[1], reverse=True)[:5]
        ):
            pct = max(6, int(round(cnt / total_sec * 100)))
            color = palette[idx % len(palette)]
            sec_bars.append(
                f'<tr>'
                f'<td width="150" style="padding:5px 8px 5px 0;font-size:12px;color:#334155;">{html.escape(sec_name)}</td>'
                f'<td style="padding:5px 0;">'
                f'  <div style="background:#e2e8f0;border-radius:6px;height:14px;width:100%;overflow:hidden;">'
                f'    <div style="background:{color};height:14px;width:{pct}%;border-radius:6px;"></div>'
                f'  </div>'
                f'</td>'
                f'<td width="72" style="padding:5px 0 5px 8px;font-size:12px;font-weight:700;color:#0f172a;text-align:right;white-space:nowrap;">{cnt}条 ({pct}%)</td>'
                f'</tr>'
            )

    sec_chart_html = (
        '<div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:10px;padding:14px 16px;margin-bottom:20px;">'
        '<div style="font-size:14px;font-weight:700;color:#0f172a;margin-bottom:10px;">🏷️ 本周各板块内容占比</div>'
        f'<table width="100%" cellpadding="0" cellspacing="0">{"".join(sec_bars)}</table>'
        '</div>'
        if sec_bars
        else ""
    )

    return kpi_html + daily_chart_html + sec_chart_html
