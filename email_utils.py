import html
import json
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
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
HTML_TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")
POSTER_FULL_SECTION_KWS = ("速记", "素材", "申论", "考点", "风向", "贴士", "趋势", "建议")
CN_DOMESTIC_DOMAINS = (
    ".cn", "jiqizhixin.com", "qbitai.com", "36kr.com", "linux.do",
    "60s.viki.moe", "weibo.com", "sina.com", "sohu.com", "163.com", "qq.com", "baidu.com",
)
FONT_HEAD = (
    '<meta charset="utf-8"><link rel="preconnect" href="https://fonts.googleapis.com">'
    '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
    '<link href="https://fonts.googleapis.com/css2?family=Noto+Sans+SC:wght@400;500;700;900&display=swap" rel="stylesheet">'
)


def get_beijing_now():
    return datetime.now(BEIJING_TZ)


def clean_text(raw, max_len=120):
    text = WHITESPACE_RE.sub(" ", html.unescape(HTML_TAG_RE.sub(" ", raw or ""))).strip()
    return text[:max_len] if max_len else text


def gnews_url(query):
    return f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"


def is_cn_domestic_url(url):
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return bool(host) and any(
        host == d or host.endswith(d) or host.endswith("." + d.lstrip(".")) for d in CN_DOMESTIC_DOMAINS
    )


def _fetch_via_proxy(url, headers, timeout, proxy_url):
    import requests
    import urllib3

    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    resp = requests.get(
        url, headers=headers, timeout=timeout, verify=False,
        proxies={"http": proxy_url, "https": proxy_url},
    )
    resp.raise_for_status()
    return resp.content


def fetch_url_bytes(url, headers=None, timeout=10, verify_ssl=True, prefer_cn_proxy=False, fallback_cn_proxy=True):
    req_headers = headers or {"User-Agent": DEFAULT_UA}
    cn_proxy = os.environ.get("CN_PROXY_URL", "").strip()
    ssl_ctx = None if verify_ssl else ssl._create_unverified_context()

    if prefer_cn_proxy and cn_proxy:
        try:
            return _fetch_via_proxy(url, req_headers, timeout, cn_proxy)
        except Exception as proxy_err:
            try:
                return urllib.request.urlopen(urllib.request.Request(url, headers=req_headers), timeout=timeout, context=ssl_ctx).read()
            except Exception:
                raise proxy_err

    try:
        return urllib.request.urlopen(urllib.request.Request(url, headers=req_headers), timeout=timeout, context=ssl_ctx).read()
    except Exception as direct_err:
        if fallback_cn_proxy and cn_proxy and is_cn_domestic_url(url):
            try:
                content = _fetch_via_proxy(url, req_headers, timeout, cn_proxy)
                print(f"[国内云隧道兜底成功] {url}")
                return content
            except Exception:
                pass
        raise direct_err


def fetch_json(url, timeout=8, ua=DEFAULT_UA):
    raw = fetch_url_bytes(url, headers={"User-Agent": ua}, timeout=timeout, fallback_cn_proxy=True)
    return json.loads(raw.decode("utf-8", errors="ignore"))


def fetch_hot_board(board_name, primary_url=None, backup_url=None, limit=20, ua=DEFAULT_UA):
    for label, url, key in (("主源", primary_url, "data"), ("备用源", backup_url, "list")):
        if not url:
            continue
        try:
            items = fetch_json(url, timeout=8, ua=ua).get(key, [])[:limit]
            if items:
                return items
        except Exception as e:
            print(f"抓取 {board_name}({label})失败: {e}")
    return []


def parse_feed_with_cn_fallback(url, user_agent=DEFAULT_UA, timeout=10):
    import feedparser

    feed = feedparser.parse(url, agent=user_agent)
    if feed.entries and getattr(feed, "status", 200) < 400:
        return feed

    cn_proxy = os.environ.get("CN_PROXY_URL", "").strip()
    if cn_proxy and is_cn_domestic_url(url):
        try:
            raw = _fetch_via_proxy(
                url,
                {"User-Agent": user_agent, "Accept": "application/rss+xml,application/xml,text/xml,*/*;q=0.8", "Accept-Language": "zh-CN,zh;q=0.9"},
                timeout, cn_proxy,
            )
            retried = feedparser.parse(raw)
            if retried.entries:
                print(f"[国内云隧道RSS兜底成功] {url}")
                return retried
        except Exception as e:
            print(f"[国内云隧道RSS重试失败] {url}: {e}")
    return feed


def call_llm_with_thinking(client, model, prompt, base_url="", temperature=0.3, thinking_max_tokens=32768, fallback_max_tokens=4096):
    is_deepseek = "deepseek.com" in (base_url or "")
    kwargs = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
        "max_tokens": thinking_max_tokens if is_deepseek else fallback_max_tokens,
    }
    if is_deepseek:
        kwargs["extra_body"] = {"thinking": {"type": "enabled"}}

    choice = client.chat.completions.create(**kwargs).choices[0]
    content = (choice.message.content or "").strip()
    reasoning = getattr(choice.message, "reasoning_content", "") or ""
    print(f"LLM 完成: finish_reason={choice.finish_reason}, reasoning_chars={len(reasoning)}, content_chars={len(content)}")

    if not content and is_deepseek:
        print("警告：思考模式返回正文为空，自动切换非思考模式重试...")
        kwargs.update(max_tokens=fallback_max_tokens, extra_body={"thinking": {"type": "disabled"}})
        content = (client.chat.completions.create(**kwargs).choices[0].message.content or "").strip()
        print(f"重试完成: content_chars={len(content)}")

    if not content:
        raise RuntimeError(f"大模型返回正文为空 (finish_reason={choice.finish_reason})")
    return content


def call_llm(prompt, temperature=0.3, thinking_max_tokens=32768, fallback_max_tokens=4096):
    from openai import OpenAI

    base_url = os.environ.get("LLM_BASE_URL") or "https://api.openai.com/v1"
    client = OpenAI(api_key=os.environ["LLM_API_KEY"], base_url=base_url)
    return call_llm_with_thinking(
        client, os.environ.get("LLM_MODEL") or "gpt-4o-mini", prompt,
        base_url=base_url, temperature=temperature,
        thinking_max_tokens=thinking_max_tokens, fallback_max_tokens=fallback_max_tokens,
    )


def _extract_domain(url):
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


def _strip_md_for_toc(text, keep_full=False):
    t = re.sub(r"\[([^\]]+)\]\(https?://[^\s)]+\)", "", text)
    t = re.sub(r"(?:链接|原文|Link)[:：]\s*https?://\S+", "", t)
    t = re.sub(r"https?://\S+", "", t)
    t = re.sub(r"^\[\d{2}-\d{2}(?:\s+\d{2}:\d{2})?\]\s*", "", t)
    t = re.sub(r"^\[[^\]]+\]\s*", "", t)
    t = t.replace("**", "").replace("`", "").strip(" ：:;；-—")
    if keep_full:
        return t
    m = re.match(r"^([^：:。！？!?]{6,75})[：:]", t)
    if m and not re.fullmatch(r"【[^】]+】", m.group(1).strip()):
        return m.group(1).strip()
    first = re.split(r"[。！？!?]", t)[0].strip()
    return (first[:67].rstrip("，、；：") + "…") if len(first) > 68 else (first or t[:66])


def _is_poster_full_section(heading_text):
    return any(kw in (heading_text or "") for kw in POSTER_FULL_SECTION_KWS)


def parse_digest_structure(md_text):
    headline, sections, current_sec, global_idx = "", [], None, 0
    lines, i = md_text.splitlines(), 0
    while i < len(lines):
        s = lines[i].strip()
        if not s:
            i += 1
            continue
        if s.startswith(">") and not headline:
            parts = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                q = re.sub(r"^(?:本周)?速读提示[:：]\s*", "", re.sub(r"^>+\s*", "", lines[i].strip())).replace("**", "").strip()
                if q:
                    parts.append(q)
                i += 1
            headline = " ".join(parts)
            continue
        h = re.match(r"^#{1,2}\s+(.+)$", s) or re.match(r"^([一二三四五六七八九十]+、.+)$", s)
        if h:
            raw_t = h.group(1).strip()
            clean_t = re.sub(r"[（(].*?[）)]", "", re.sub(r"^[🏆📂📈📝🗓️🤖🏛️✨🔥📌]+\s*", "", re.sub(r"^[一二三四五六七八九十]+、\s*", "", raw_t))).strip()
            current_sec = {"title": clean_t or raw_t, "items": []}
            sections.append(current_sec)
            i += 1
            continue
        m_item = re.match(r"^(?:\d+[.、]|[-*•])\s+(.+)$", s)
        if m_item:
            body = m_item.group(1)
            i += 1
            while i < len(lines):
                nxt, nxt_s = lines[i], lines[i].strip()
                if nxt_s and (nxt.startswith("  ") or nxt_s.startswith(("http", "链接"))) and not re.match(r"^(\d+[.、]|[-*•#>|])", nxt_s):
                    body += " " + nxt_s
                    i += 1
                else:
                    break
            if current_sec is None:
                current_sec = {"title": "今日重点", "items": []}
                sections.append(current_sec)
            global_idx += 1
            keep_full = (not re.search(r"https?://", body)) or _is_poster_full_section(current_sec["title"]) or ("行程" in current_sec["title"])
            current_sec["items"].append((f"{global_idx:02d}", _strip_md_for_toc(body, keep_full=keep_full)))
            continue
        i += 1

    non_empty = [sec for sec in sections if sec["items"]]
    if not headline and non_empty:
        headline = non_empty[0]["items"][0][1]
    return headline, non_empty, global_idx


def _bold_lead_tag(escaped_text):
    return re.sub(r"^(【[^】]+】\s*[:：]?)", r'<strong style="color:#0f172a;font-weight:700;">\1</strong>', escaped_text)


def build_poster_html(md_text, badge_text="AI早报", poster_title="AI日报", accent_color="#2563eb",
                      bg_gradient="linear-gradient(180deg, #dcf2f8 0%, #eef7fb 50%, #f4f9fc 100%)", date_obj=None):
    now = date_obj or get_beijing_now()
    date_banner = f"{now.strftime('%y')}年{now.month}月{now.day}日 {WEEKDAYS_CN[now.weekday()]} {poster_title}"
    headline, sections, total_items = parse_digest_structure(md_text)
    if not sections:
        return None
    cards = "".join(
        f'<div class="sec-card"><div class="sec-title">{html.escape(s["title"])}</div>'
        + "".join(f'<div class="toc-row"><span class="toc-num">{n}</span><span class="toc-text">{_bold_lead_tag(html.escape(t))}</span></div>' for n, t in s["items"])
        + "</div>"
        for s in sections
    )
    css = (
        f'*{{box-sizing:border-box;margin:0;padding:0}}body{{width:600px;background:#fff;font-family:"Noto Sans SC","Noto Sans CJK SC","PingFang SC","Microsoft YaHei",sans-serif;-webkit-font-smoothing:antialiased}}'
        f'.poster-root{{width:600px;overflow:hidden;background:{bg_gradient}}}'
        f'.cover{{padding:26px 28px 24px;background:radial-gradient(circle at 92% 18%,rgba(0,0,0,.03) 0%,transparent 45%),linear-gradient(135deg,#f7f4ee 0%,#efeae0 100%);border-bottom:2px solid rgba(15,23,42,.08)}}'
        f'.cover-top{{display:flex;justify-content:space-between;align-items:center;margin-bottom:16px}}'
        f'.cover-badge{{display:inline-block;background:{accent_color};color:#fff;font-size:20px;font-weight:800;padding:5px 16px;border-radius:6px;letter-spacing:1px;box-shadow:0 3px 8px rgba(0,0,0,.12)}}'
        f'.cover-date{{font-size:20px;font-weight:800;color:#1e293b}}'
        f'.cover-headline{{font-size:14.5px;font-weight:500;line-height:1.72;color:#1e293b;padding:12px 15px;background:rgba(255,255,255,.82);border-left:4px solid {accent_color};border-radius:0 10px 10px 0}}'
        f'.cover-headline-label{{font-weight:800;color:{accent_color}}}.toc-wrap{{padding:22px 24px 24px}}'
        f'.toc-kicker{{font-size:13px;font-weight:700;color:{accent_color};margin-bottom:6px;display:flex;align-items:center;gap:6px}}'
        f'.toc-dot{{display:inline-block;width:8px;height:8px;border-radius:50%;background:{accent_color}}}'
        f'.toc-main-title{{font-size:26px;font-weight:900;color:#0f172a;line-height:1.25}}.toc-meta{{font-size:13px;font-weight:600;color:#475569;margin:6px 0 18px}}'
        f'.sec-card{{background:#fff;border-radius:14px;padding:16px 18px;margin-bottom:14px;box-shadow:0 4px 14px rgba(15,23,42,.06)}}'
        f'.sec-title{{font-size:17px;font-weight:800;color:{accent_color};margin-bottom:10px;padding-bottom:6px;border-bottom:1px solid #f1f5f9}}'
        f'.toc-row{{display:flex;align-items:baseline;gap:10px;margin-bottom:8px;line-height:1.5}}.toc-row:last-child{{margin-bottom:0}}'
        f'.toc-num{{font-size:14px;font-weight:800;color:{accent_color};min-width:22px;font-variant-numeric:tabular-nums}}'
        f'.toc-text{{font-size:14px;font-weight:500;color:#1e293b}}.poster-footer{{margin-top:8px;display:flex;justify-content:space-between;font-size:12px;color:#64748b}}'
    )
    return (
        f'<!DOCTYPE html><html lang="zh-CN"><head>{FONT_HEAD}<style>{css}</style></head><body>'
        f'<div class="poster-root" id="poster"><div class="cover"><div class="cover-top">'
        f'<span class="cover-badge">{html.escape(badge_text)}</span><span class="cover-date">{now.month}月{now.day}日</span></div>'
        f'<div class="cover-headline"><span class="cover-headline-label">速读提示：</span>{html.escape(headline)}</div></div>'
        f'<div class="toc-wrap"><div class="toc-kicker"><span class="toc-dot"></span>今日目录</div>'
        f'<div class="toc-main-title">{html.escape(date_banner)}</div>'
        f'<div class="toc-meta">共 {total_items} 条 · {len(sections)} 个板块 · 对应下方编号可直达原文核查</div>{cards}'
        f'<div class="poster-footer"><span>下滑邮件按编号查看详情与原始出处链接</span><span>智能情报助手</span></div></div></div></body></html>'
    )


def build_weekly_poster_html(md_text, badge_text="AI周刊", poster_title="AI 行业每周复盘", date_range="",
                             daily_counts=None, section_counts=None, accent_color="#2563eb",
                             cover_gradient="linear-gradient(135deg, #0f172a 0%, #1e3a8a 100%)",
                             pill_bg="#38bdf8", pill_color="#0f172a", date_obj=None):
    now = date_obj or get_beijing_now()
    week_num = now.isocalendar()[1]
    period_label = date_range or f"{now.strftime('%Y')}年第{week_num}周"
    headline, sections, _ = parse_digest_structure(md_text)
    daily_counts, section_counts = daily_counts or [], section_counts or {}
    total_days, total_items = len(daily_counts), sum(c for _, c in daily_counts)
    top_sec = max(section_counts.items(), key=lambda kv: kv[1])[0] if section_counts else "综合热点"
    top_sec = (top_sec[:8] + "…") if len(top_sec) > 8 else top_sec

    max_day = max((c for _, c in daily_counts), default=1) or 1
    mini_cols = "".join(
        f'<div class="bar-col"><div class="bar-val">{cnt}</div>'
        f'<div class="bar-track"><div class="bar-fill" style="height:{max(10, int(round(cnt / max_day * 48))) if cnt else 6}px"></div></div>'
        f'<div class="bar-lbl">{d[5:]}</div></div>'
        for d, cnt in daily_counts[-7:]
    )
    chart_block = f'<div class="chart-card"><div class="card-kicker">📊 本周资讯热度曲线（日均收录条数）</div><div class="bar-chart">{mini_cols}</div></div>' if mini_cols else ""

    medals = {1: "#f59e0b", 2: "#64748b", 3: "#b45309"}
    sec_cards = []
    for s_idx, sec in enumerate(sections):
        is_top = s_idx == 0 or "TOP" in sec["title"].upper() or "核心事件" in sec["title"]
        rows = "".join(
            f'<div class="wk-row">'
            + (f'<span class="top-medal" style="background:{medals[i]}">TOP {i}</span>' if is_top and i <= 3 else f'<span class="wk-num">{num}</span>')
            + f'<span class="wk-text">{_bold_lead_tag(html.escape(txt))}</span></div>'
            for i, (num, txt) in enumerate(sec["items"][:8], 1)
        )
        sec_cards.append(f'<div class="wk-card"><div class="wk-card-title">{"🏆" if is_top else "💡"} {html.escape(sec["title"])}</div>{rows}</div>')
    if not sec_cards and not chart_block:
        return None

    css = (
        f'*{{box-sizing:border-box;margin:0;padding:0}}body{{width:600px;background:#fff;font-family:"Noto Sans SC","Noto Sans CJK SC","PingFang SC","Microsoft YaHei",sans-serif;-webkit-font-smoothing:antialiased}}'
        f'.poster-root{{width:600px;background:#f1f5f9;overflow:hidden}}.mag-cover{{background:{cover_gradient};color:#fff;padding:28px 28px 24px}}'
        f'.mag-top{{display:flex;justify-content:space-between;align-items:center;margin-bottom:16px}}'
        f'.mag-pill{{display:inline-block;background:{pill_bg};color:{pill_color};font-size:13px;font-weight:900;padding:4px 12px;border-radius:20px;letter-spacing:.8px}}'
        f'.mag-period{{font-size:13px;font-weight:600;opacity:.88}}.mag-title{{font-size:26px;font-weight:900;line-height:1.3;margin-bottom:10px}}'
        f'.mag-headline{{font-size:14px;line-height:1.6;color:rgba(255,255,255,.9);padding:10px 14px;background:rgba(255,255,255,.1);border-left:3px solid {pill_bg};border-radius:0 8px 8px 0;margin-bottom:18px}}'
        f'.kpi-grid{{display:flex;gap:10px}}.kpi-box{{flex:1;background:rgba(255,255,255,.12);border:1px solid rgba(255,255,255,.18);border-radius:10px;padding:10px 8px;text-align:center}}'
        f'.kpi-num{{font-size:18px;font-weight:900;color:#fff}}.kpi-lbl{{font-size:11px;color:rgba(255,255,255,.78);margin-top:2px}}'
        f'.mag-body{{padding:20px 22px 22px}}.chart-card,.wk-card{{background:#fff;border-radius:14px;padding:16px 18px;margin-bottom:14px;box-shadow:0 4px 14px rgba(15,23,42,.06)}}'
        f'.card-kicker,.wk-card-title{{font-size:15px;font-weight:800;color:#0f172a;margin-bottom:12px;padding-bottom:8px;border-bottom:1px solid #f1f5f9}}'
        f'.bar-chart{{display:flex;align-items:flex-end;justify-content:space-between;gap:8px;padding-top:4px}}.bar-col{{flex:1;display:flex;flex-direction:column;align-items:center}}'
        f'.bar-val{{font-size:11px;font-weight:700;color:{accent_color};margin-bottom:4px}}.bar-track{{width:24px;height:52px;background:#f1f5f9;border-radius:6px;display:flex;align-items:flex-end;overflow:hidden}}'
        f'.bar-fill{{width:100%;background:{accent_color};border-radius:6px}}.bar-lbl{{font-size:11px;color:#64748b;margin-top:5px}}'
        f'.wk-row{{display:flex;align-items:baseline;gap:10px;margin-bottom:9px;line-height:1.55}}.wk-row:last-child{{margin-bottom:0}}'
        f'.top-medal{{display:inline-block;color:#fff;font-size:10px;font-weight:900;padding:2px 6px;border-radius:5px;white-space:nowrap;flex-shrink:0}}'
        f'.wk-num{{font-size:13px;font-weight:800;color:{accent_color};min-width:22px;flex-shrink:0}}.wk-text{{font-size:13.5px;color:#1e293b}}'
        f'.mag-footer{{display:flex;justify-content:space-between;font-size:11.5px;color:#64748b;padding-top:4px}}'
    )
    hl_html = f'<div class="mag-headline">{html.escape(headline)}</div>' if headline else ""
    return (
        f'<!DOCTYPE html><html lang="zh-CN"><head>{FONT_HEAD}<style>{css}</style></head><body>'
        f'<div class="poster-root" id="poster"><div class="mag-cover"><div class="mag-top">'
        f'<span class="mag-pill">WEEKLY · {html.escape(badge_text)}</span><span class="mag-period">第 {week_num} 周 · {html.escape(period_label)}</span></div>'
        f'<div class="mag-title">{html.escape(poster_title)}</div>{hl_html}<div class="kpi-grid">'
        f'<div class="kpi-box"><div class="kpi-num">{total_days} 天</div><div class="kpi-lbl">本周归档</div></div>'
        f'<div class="kpi-box"><div class="kpi-num">{total_items} 条</div><div class="kpi-lbl">累计精选</div></div>'
        f'<div class="kpi-box"><div class="kpi-num" style="font-size:14px;padding-top:3px">{html.escape(top_sec)}</div><div class="kpi-lbl">最热焦点</div></div></div></div>'
        f'<div class="mag-body">{chart_block}{"".join(sec_cards)}'
        f'<div class="mag-footer"><span>下滑邮件查看完整速查索引表与原始链接</span><span>智能情报周刊</span></div></div></div></body></html>'
    )


def render_poster_png(poster_html):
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
                browser = p.chromium.launch(channel="chrome")
            except Exception:
                browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 600, "height": 900}, device_scale_factor=2)
            page.set_content(poster_html, wait_until="networkidle", timeout=15000)
            try:
                page.evaluate("() => document.fonts.ready")
            except Exception:
                pass
            png = page.locator("#poster").screenshot(type="png", timeout=15000)
            browser.close()
            print(f"今日目录长图生成成功: {len(png) // 1024} KB")
            return png
    except Exception as e:
        print(f"警告：目录长图渲染失败，已自动降级为纯 HTML 邮件: {e}")
        return None


def _format_inline_md(text, accent_color):
    tokens = []

    def badge(url, label="查看原文"):
        u = url.rstrip(".,;:!?)]}>，。；：！？】）")
        dom = _extract_domain(u)
        lbl = f"{label} · {dom}" if dom and dom not in label else label
        idx = len(tokens)
        tokens.append(
            f'<a href="{html.escape(u, quote=True)}" target="_blank" style="display:inline-block;padding:2px 8px;margin-left:6px;'
            f'font-size:12px;font-weight:600;color:{accent_color};background:#f1f5f9;border:1px solid #cbd5e1;border-radius:999px;text-decoration:none;white-space:nowrap">{html.escape(lbl)} ↗</a>'
        )
        return f"@@TOKEN_{idx}@@"

    text = re.sub(r"\[([^\]]+)\]\((https?://[^\s)]+)\)", lambda m: badge(m.group(2), m.group(1)), text)
    text = re.sub(r"(?:链接|原文|Link)[:：]\s*(https?://\S+)", lambda m: badge(m.group(1)), text)
    text = re.sub(r"(https?://\S+)", lambda m: badge(m.group(1)), text)
    esc = html.escape(text)
    esc = re.sub(r"\[(\d{2}-\d{2}(?:\s+\d{2}:\d{2})?|热搜[^\]]*)\]", r'<span style="display:inline-block;padding:1px 6px;margin-right:6px;font-size:11px;font-weight:600;color:#475569;background:#e2e8f0;border-radius:4px;vertical-align:middle">\1</span>', esc)
    esc = re.sub(r"\*\*(.+?)\*\*", r'<strong style="color:#0f172a;font-weight:700">\1</strong>', esc)
    esc = re.sub(r"`([^`]+)`", r'<code style="padding:1px 5px;font-size:12px;background:#f1f5f9;border-radius:4px;color:#0f172a;font-family:Consolas,monospace">\1</code>', esc)
    for idx, tok in enumerate(tokens):
        esc = esc.replace(f"@@TOKEN_{idx}@@", tok)
    return esc


def _render_table(table_lines, accent_color):
    rows = [[c.strip() for c in ln.strip().strip("|").split("|")] for ln in table_lines]
    if len(rows) < 2:
        return ""
    ths = "".join(f'<th style="padding:8px 10px;text-align:left;font-size:13px;background:#f8fafc;color:#334155;border-bottom:2px solid {accent_color};font-weight:700">{_format_inline_md(c, accent_color)}</th>' for c in rows[0])
    body = [r for r in rows[1:] if not all(re.fullmatch(r"[:\-\s]+", c or "-") for c in r)]
    trs = "".join(
        f'<tr style="background:{"#fff" if idx % 2 == 0 else "#f8fafc"}">'
        + "".join(f'<td style="padding:8px 10px;font-size:13px;color:#334155;border-bottom:1px solid #e2e8f0;vertical-align:top">{_format_inline_md(c, accent_color)}</td>' for c in r)
        + "</tr>"
        for idx, r in enumerate(body)
    )
    return f'<table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;margin:12px 0 18px;border:1px solid #e2e8f0;border-radius:8px;overflow:hidden"><thead><tr>{ths}</tr></thead><tbody>{trs}</tbody></table>'


def render_markdown_to_html(md_text, title, subtitle="", accent_color="#2563eb", header_emoji="📰",
                            extra_top_html="", has_poster=False, header_bg=None, poster_caption=None):
    lines, blocks, global_idx, skipped_quote, skip_sec, i = md_text.splitlines(), [], 0, False, False, 0
    while i < len(lines):
        s = lines[i].strip()
        if not s:
            i += 1
            continue
        if re.fullmatch(r"[-*_]{3,}", s):
            if not skip_sec:
                blocks.append('<hr style="border:none;border-top:1px solid #e2e8f0;margin:18px 0">')
            i += 1
            continue
        if s.startswith("|") and "|" in s[1:]:
            t_lines = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                t_lines.append(lines[i].strip())
                i += 1
            blocks.append(_render_table(t_lines, accent_color))
            continue
        if s.startswith(">"):
            q_lines = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                q_lines.append(lines[i].strip().lstrip(">").strip())
                i += 1
            if has_poster and not skipped_quote:
                skipped_quote = True
                continue
            if not skip_sec:
                q_html = "<br>".join(_format_inline_md(q, accent_color) for q in q_lines if q)
                blocks.append(f'<div style="margin:0 0 18px;padding:14px 16px;background:#f8fafc;border-left:4px solid {accent_color};border-radius:0 10px 10px 0;font-size:14px;line-height:1.7;color:#1e293b">{q_html}</div>')
            continue
        hm, cnm = re.match(r"^(#{1,3})\s+(.+)$", s), re.match(r"^([一二三四五六七八九十]+、.+)$", s)
        if hm or cnm:
            level = len(hm.group(1)) if hm else 2
            raw_h = (hm.group(2) if hm else cnm.group(1)).strip()
            skip_sec = bool(has_poster and _is_poster_full_section(raw_h))
            if not skip_sec:
                ht = _format_inline_md(raw_h, accent_color)
                if level == 1:
                    blocks.append(f'<h2 style="margin:20px 0 12px;font-size:18px;font-weight:700;color:#0f172a;border-bottom:2px solid {accent_color};padding-bottom:6px">{ht}</h2>')
                elif level == 2:
                    blocks.append(f'<h3 style="margin:22px 0 12px;padding:9px 14px;font-size:16px;font-weight:800;color:{accent_color};background:#f8fafc;border-left:4px solid {accent_color};border-radius:6px">{ht}</h3>')
                else:
                    blocks.append(f'<h4 style="margin:14px 0 8px;font-size:14px;font-weight:700;color:{accent_color}">{ht}</h4>')
            i += 1
            continue
        if re.match(r"^(?:\d+[.、]|[-*•])\s+(.+)$", s):
            items_html = []
            while i < len(lines):
                m_it = re.match(r"^(?:\d+[.、]|[-*•])\s+(.+)$", lines[i].strip())
                if not m_it:
                    break
                global_idx += 1
                body_t = m_it.group(1)
                i += 1
                while i < len(lines):
                    nxt, nxt_s = lines[i], lines[i].strip()
                    if nxt_s and (nxt.startswith("  ") or nxt_s.startswith(("http", "链接"))) and not re.match(r"^(\d+[.、]|[-*•#>|])", nxt_s):
                        body_t += " " + nxt_s
                        i += 1
                    else:
                        break
                if not skip_sec:
                    badge = f'<span style="display:inline-block;min-width:24px;height:20px;line-height:20px;text-align:center;font-size:11px;font-weight:800;color:#fff;background:{accent_color};border-radius:6px;margin-right:8px;vertical-align:middle">{global_idx:02d}</span>'
                    items_html.append(f'<div style="padding:11px 14px;margin-bottom:9px;background:#fff;border:1px solid #e2e8f0;border-radius:10px;font-size:14px;line-height:1.68;color:#1e293b">{badge}<span>{_format_inline_md(body_t, accent_color)}</span></div>')
            if items_html:
                blocks.append("".join(items_html))
            continue
        if not skip_sec:
            blocks.append(f'<p style="margin:0 0 12px;font-size:14px;line-height:1.7;color:#334155">{_format_inline_md(s, accent_color)}</p>')
        i += 1

    cap = poster_caption or "👆 长按或右键可保存「今日目录」长图 · 下方详情与上方 01/02/03 编号一一对应，附原文域名便于核查"
    poster_block = (
        f'<div style="margin:0 0 20px;text-align:center"><img src="cid:daily_poster" alt="信息汇总长图" style="width:100%;max-width:600px;height:auto;border-radius:12px;border:1px solid #e2e8f0;display:block;margin:0 auto">'
        f'<div style="margin-top:6px;font-size:12px;color:#64748b">{html.escape(cap)}</div></div>'
        if has_poster else ""
    )
    sub_block = f'<div style="margin-top:6px;font-size:13px;color:rgba(255,255,255,.88)">{html.escape(subtitle)}</div>' if subtitle else ""
    bg = header_bg or f"linear-gradient(135deg, {accent_color}, #1e293b)"
    return (
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"></head>'
        '<body style="margin:0;padding:0;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',\'PingFang SC\',\'Microsoft YaHei\',sans-serif">'
        '<table width="100%" cellpadding="0" cellspacing="0" style="background:#f1f5f9;padding:24px 12px"><tr><td align="center">'
        '<table width="100%" cellpadding="0" cellspacing="0" style="max-width:720px;background:#fff;border-radius:14px;overflow:hidden;box-shadow:0 4px 18px rgba(15,23,42,.08)">'
        f'<tr><td style="background:{bg};padding:22px 26px;color:#fff"><div style="font-size:20px;font-weight:700;line-height:1.4">{header_emoji} {html.escape(title)}</div>{sub_block}</td></tr>'
        f'<tr><td style="padding:22px 24px 10px">{poster_block}{extra_top_html}{"".join(blocks)}</td></tr>'
        '<tr><td style="padding:14px 24px 20px;background:#f8fafc;border-top:1px solid #e2e8f0;font-size:12px;color:#64748b;text-align:center">由 GitHub Actions + DeepSeek 自动采集整理推送 · 所有内容均附原始出处链接便于核查</td></tr>'
        '</table></td></tr></table></body></html>'
    )


def send_html_email(subject, sender_name, md_content, receivers_raw, accent_color="#2563eb", header_emoji="📰",
                    subtitle="", extra_top_html="", enable_poster=True, poster_badge="每日早报", poster_title="每日情报",
                    poster_bg_gradient="linear-gradient(180deg, #dcf2f8 0%, #eef7fb 50%, #f4f9fc 100%)",
                    poster_html_override=None, header_bg=None, poster_caption=None):
    if not md_content or not md_content.strip():
        raise ValueError("邮件正文为空，拒绝发送")
    receivers = [r.strip() for r in re.split(r"[,，;；、\s]+", receivers_raw or "") if r.strip()]
    if not receivers:
        raise ValueError("未配置有效的收件邮箱")

    poster_png = None
    if enable_poster:
        p_html = poster_html_override or build_poster_html(md_content, poster_badge, poster_title, accent_color, poster_bg_gradient)
        poster_png = render_poster_png(p_html)

    html_body = render_markdown_to_html(
        md_content, subject, subtitle, accent_color, header_emoji, extra_top_html,
        has_poster=bool(poster_png), header_bg=header_bg, poster_caption=poster_caption,
    )
    sender, password = os.environ["EMAIL_SENDER"], os.environ["EMAIL_PASSWORD"]
    date_tag, failed = get_beijing_now().strftime("%Y-%m-%d"), []
    with smtplib.SMTP_SSL(os.environ["SMTP_SERVER"], int(os.environ.get("SMTP_PORT") or 465)) as srv:
        srv.login(sender, password)
        for recv in receivers:
            try:
                root = MIMEMultipart("related")
                root["From"], root["To"], root["Subject"] = formataddr((str(Header(sender_name, "utf-8")), sender)), recv, Header(subject, "utf-8")
                alt = MIMEMultipart("alternative")
                alt.attach(MIMEText(md_content, "plain", "utf-8"))
                alt.attach(MIMEText(html_body, "html", "utf-8"))
                root.attach(alt)
                if poster_png:
                    img = MIMEImage(poster_png, _subtype="png")
                    img.add_header("Content-ID", "<daily_poster>")
                    img.add_header("Content-Disposition", "inline", filename=f"digest_{date_tag}.png")
                    root.attach(img)
                srv.sendmail(sender, [recv], root.as_string())
                print(f"发送成功 -> {recv}")
            except Exception as e:
                print(f"发送失败 -> {recv}: {e}")
                failed.append(recv)
    if len(failed) == len(receivers):
        raise RuntimeError(f"所有收件邮箱均发送失败: {failed}")
    print(f"邮件发送完成：成功 {len(receivers) - len(failed)} 个，失败 {len(failed)} 个。")


def save_daily_archive(category, md_content, date_str=None):
    if not md_content or not md_content.strip():
        return None
    target_dir = ARCHIVE_ROOT / category
    target_dir.mkdir(parents=True, exist_ok=True)
    target_file = target_dir / f"{date_str or get_beijing_now().strftime('%Y-%m-%d')}.md"
    target_file.write_text(md_content.strip() + "\n", encoding="utf-8")
    print(f"已归档日报: {target_file}")
    return target_file


def load_weekly_archives(category, days=7):
    target_dir = ARCHIVE_ROOT / category
    if not target_dir.exists():
        return []
    today = get_beijing_now().date()
    cutoff, records = today - timedelta(days=days - 1), []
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
    total_days, total_items = len(daily_counts), sum(c for _, c in daily_counts)
    top_sec = max(section_counts.items(), key=lambda kv: kv[1])[0] if section_counts else "综合动态"
    top_sec = (top_sec[:10] + "…") if len(top_sec) > 10 else top_sec
    td_s = 'width="33%" style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:12px 10px;text-align:center"'
    kpi = (
        '<table width="100%" cellpadding="0" cellspacing="0" style="margin-bottom:18px;border-collapse:separate;border-spacing:8px 0"><tr>'
        f'<td {td_s}><div style="font-size:20px;line-height:1">📅</div><div style="font-size:22px;font-weight:700;color:{accent_color};margin-top:4px">{total_days} 天</div><div style="font-size:12px;color:#64748b;margin-top:2px">本周归档天数</div></td>'
        f'<td {td_s}><div style="font-size:20px;line-height:1">📌</div><div style="font-size:22px;font-weight:700;color:{accent_color};margin-top:4px">{total_items} 条</div><div style="font-size:12px;color:#64748b;margin-top:2px">累计精选资讯</div></td>'
        f'<td {td_s}><div style="font-size:20px;line-height:1">🔥</div><div style="font-size:15px;font-weight:700;color:{accent_color};margin-top:8px">{html.escape(top_sec)}</div><div style="font-size:12px;color:#64748b;margin-top:4px">本周最热板块</div></td>'
        '</tr></table>'
    )
    max_day = max((c for _, c in daily_counts), default=1) or 1
    day_bars = "".join(
        f'<tr><td width="56" style="padding:4px 6px 4px 0;font-size:12px;color:#475569;white-space:nowrap">{d[5:]}</td>'
        f'<td style="padding:4px 0"><div style="background:#e2e8f0;border-radius:6px;height:14px;overflow:hidden"><div style="background:{accent_color};height:14px;width:{max(8, int(round(c / max_day * 100))) if c else 4}%;border-radius:6px"></div></div></td>'
        f'<td width="46" style="padding:4px 0 4px 8px;font-size:12px;font-weight:700;color:#0f172a;text-align:right;white-space:nowrap">{c} 条</td></tr>'
        for d, c in daily_counts
    )
    daily_html = f'<div style="background:#fff;border:1px solid #e2e8f0;border-radius:10px;padding:14px 16px;margin-bottom:16px"><div style="font-size:14px;font-weight:700;color:#0f172a;margin-bottom:10px">📊 本周每日资讯量分布</div><table width="100%" cellpadding="0" cellspacing="0">{day_bars}</table></div>' if day_bars else ""

    palette = [accent_color, "#0ea5e9", "#10b981", "#f59e0b", "#8b5cf6"]
    tot_s = sum(section_counts.values()) or 1
    sec_bars = "".join(
        f'<tr><td width="150" style="padding:5px 8px 5px 0;font-size:12px;color:#334155">{html.escape(k)}</td>'
        f'<td style="padding:5px 0"><div style="background:#e2e8f0;border-radius:6px;height:14px;overflow:hidden"><div style="background:{palette[idx % 5]};height:14px;width:{max(6, int(round(v / tot_s * 100)))}%;border-radius:6px"></div></div></td>'
        f'<td width="72" style="padding:5px 0 5px 8px;font-size:12px;font-weight:700;color:#0f172a;text-align:right;white-space:nowrap">{v}条 ({max(6, int(round(v / tot_s * 100)))}%)</td></tr>'
        for idx, (k, v) in enumerate(sorted(section_counts.items(), key=lambda kv: kv[1], reverse=True)[:5])
    )
    sec_html = f'<div style="background:#fff;border:1px solid #e2e8f0;border-radius:10px;padding:14px 16px;margin-bottom:20px"><div style="font-size:14px;font-weight:700;color:#0f172a;margin-bottom:10px">🏷️ 本周各板块内容占比</div><table width="100%" cellpadding="0" cellspacing="0">{sec_bars}</table></div>' if sec_bars else ""
    return kpi + daily_html + sec_html
