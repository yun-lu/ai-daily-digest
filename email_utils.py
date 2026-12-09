import html
import os
import re
import smtplib
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from pathlib import Path

BEIJING_TZ = timezone(timedelta(hours=8))
ARCHIVE_ROOT = Path(__file__).resolve().parent / "archive"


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

    # 兜底：若思考模式把预算耗尽导致 content 为空，自动关闭思考重试一次，绝不发空白邮件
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


def _format_inline_md(text, accent_color):
    """处理行内 Markdown：转义 HTML、加粗、行内代码、时间徽章、Markdown 链接与裸 URL 折叠。"""
    # 1. 先提取 Markdown 链接 [label](url)
    tokens = []

    def _stash(html_snippet):
        idx = len(tokens)
        tokens.append(html_snippet)
        return f"@@TOKEN_{idx}@@"

    def _replace_md_link(m):
        label = html.escape(m.group(1).strip()) or "查看原文"
        url = html.escape(m.group(2).strip(), quote=True)
        return _stash(
            f'<a href="{url}" target="_blank" style="color:{accent_color};'
            f'text-decoration:none;font-weight:600;">{label} ↗</a>'
        )

    text = re.sub(r"\[([^\]]+)\]\((https?://[^\s)]+)\)", _replace_md_link, text)

    # 2. 提取「链接: https://...」或裸 URL，折叠成美观的胶囊按钮，避免超长乱码链接刷屏
    def _replace_raw_url(m):
        url = html.escape(m.group(1).rstrip(".,;。)）]】"), quote=True)
        return _stash(
            f' <a href="{url}" target="_blank" style="display:inline-block;'
            f'padding:1px 7px;margin-left:4px;font-size:12px;color:{accent_color};'
            f'background-color:#f1f5f9;border:1px solid #cbd5e1;border-radius:10px;'
            f'text-decoration:none;white-space:nowrap;">查看原文 ↗</a>'
        )

    text = re.sub(r"(?:链接|原文|Link)[:：]\s*(https?://\S+)", _replace_raw_url, text)
    text = re.sub(r"(https?://\S+)", _replace_raw_url, text)

    # 3. HTML 转义剩余普通文本
    escaped = html.escape(text)

    # 4. 时间徽章 [12-09 21:55] 或 [12-09]
    escaped = re.sub(
        r"\[(\d{2}-\d{2}(?:\s+\d{2}:\d{2})?|热搜[^\]]*)\]",
        r'<span style="display:inline-block;padding:1px 6px;margin-right:6px;'
        r'font-size:11px;font-weight:600;color:#475569;background-color:#e2e8f0;'
        r'border-radius:4px;vertical-align:middle;">\1</span>',
        escaped,
    )

    # 5. 加粗 **text** 与行内代码 `code`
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

    # 6. 还原链接 token
    for idx, snippet in enumerate(tokens):
        escaped = escaped.replace(f"@@TOKEN_{idx}@@", snippet)

    return escaped


def _render_table(table_lines, accent_color):
    """将 Markdown 表格渲染为适配邮件客户端的精致 HTML 表格。"""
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


def render_markdown_to_html(
    md_text,
    title,
    subtitle="",
    accent_color="#2563eb",
    header_emoji="📰",
    extra_top_html="",
):
    """将 Markdown 日报/周报转换为适配 Gmail / QQ / 126 邮箱的高颜值内联 CSS HTML。"""
    lines = md_text.splitlines()
    blocks = []
    i = 0

    while i < len(lines):
        raw = lines[i].rstrip()
        stripped = raw.strip()

        if not stripped:
            i += 1
            continue

        # 过滤水平分割线
        if re.fullmatch(r"[-*_]{3,}", stripped):
            blocks.append(
                '<hr style="border:none;border-top:1px solid #e2e8f0;margin:18px 0;">'
            )
            i += 1
            continue

        # Markdown 表格
        if stripped.startswith("|") and "|" in stripped[1:]:
            table_lines = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                table_lines.append(lines[i].strip())
                i += 1
            blocks.append(_render_table(table_lines, accent_color))
            continue

        # 引用块（如 > 速读提示：...）渲染为高亮速读卡片
        if stripped.startswith(">"):
            quote_lines = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                quote_lines.append(lines[i].strip().lstrip(">").strip())
                i += 1
            quote_html = "<br>".join(
                _format_inline_md(ql, accent_color) for ql in quote_lines if ql
            )
            blocks.append(
                f'<div style="margin:0 0 18px 0;padding:14px 16px;'
                f'background-color:#f8fafc;border-left:4px solid {accent_color};'
                f'border-radius:0 8px 8px 0;font-size:14px;line-height:1.7;color:#1e293b;">'
                f"{quote_html}</div>"
            )
            continue

        # 标题（# / ## / ### 或 一、二、三、开头的大板块标题）
        h_match = re.match(r"^(#{1,3})\s+(.+)$", stripped)
        cn_h_match = re.match(r"^([一二三四五六七八九十]+、.+)$", stripped)
        if h_match:
            level = len(h_match.group(1))
            text = _format_inline_md(h_match.group(2).strip(), accent_color)
            if level == 1:
                blocks.append(
                    f'<h2 style="margin:20px 0 12px 0;font-size:18px;font-weight:700;'
                    f'color:#0f172a;border-bottom:2px solid {accent_color};padding-bottom:6px;">'
                    f"{text}</h2>"
                )
            elif level == 2:
                blocks.append(
                    f'<h3 style="margin:22px 0 12px 0;padding:8px 12px;font-size:16px;'
                    f'font-weight:700;color:#0f172a;background-color:#f1f5f9;'
                    f'border-left:4px solid {accent_color};border-radius:4px;">{text}</h3>'
                )
            else:
                blocks.append(
                    f'<h4 style="margin:14px 0 8px 0;font-size:14px;font-weight:700;'
                    f'color:{accent_color};">{text}</h4>'
                )
            i += 1
            continue
        if cn_h_match:
            text = _format_inline_md(cn_h_match.group(1).strip(), accent_color)
            blocks.append(
                f'<h3 style="margin:22px 0 12px 0;padding:8px 12px;font-size:16px;'
                f'font-weight:700;color:#0f172a;background-color:#f1f5f9;'
                f'border-left:4px solid {accent_color};border-radius:4px;">{text}</h3>'
            )
            i += 1
            continue

        # 有序或无序列表项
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
                badge = (
                    f'<span style="display:inline-block;min-width:20px;height:20px;'
                    f'line-height:20px;text-align:center;font-size:11px;font-weight:700;'
                    f'color:#ffffff;background-color:{accent_color};border-radius:50%;'
                    f'margin-right:8px;vertical-align:top;">{m_ol.group(1)}</span>'
                    if m_ol
                    else f'<span style="color:{accent_color};font-weight:700;'
                    f'margin-right:8px;">●</span>'
                )
                body_text = m_ol.group(2) if m_ol else m_ul.group(1)
                # 合并紧随其后的缩进续行（例如单独一行的链接）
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
                items_html.append(
                    f'<div style="padding:10px 12px;margin-bottom:8px;background-color:#ffffff;'
                    f'border:1px solid #e2e8f0;border-radius:8px;font-size:14px;'
                    f'line-height:1.65;color:#1e293b;">'
                    f'{badge}<span>{_format_inline_md(body_text, accent_color)}</span></div>'
                )
            blocks.append("".join(items_html))
            continue

        # 普通段落
        blocks.append(
            f'<p style="margin:0 0 12px 0;font-size:14px;line-height:1.7;color:#334155;">'
            f'{_format_inline_md(stripped, accent_color)}</p>'
        )
        i += 1

    body_html = "\n".join(blocks)
    safe_title = html.escape(title)
    safe_subtitle = html.escape(subtitle)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"></head>
<body style="margin:0;padding:0;background-color:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;">
  <table width="100%" cellpadding="0" cellspacing="0" style="background-color:#f1f5f9;padding:20px 10px;">
    <tr>
      <td align="center">
        <table width="100%" cellpadding="0" cellspacing="0" style="max-width:720px;background-color:#ffffff;border-radius:12px;overflow:hidden;border:1px solid #e2e8f0;">
          <tr>
            <td style="background-color:{accent_color};padding:22px 26px;color:#ffffff;">
              <div style="font-size:21px;font-weight:700;line-height:1.35;">{header_emoji} {safe_title}</div>
              {f'<div style="margin-top:6px;font-size:13px;opacity:0.9;">{safe_subtitle}</div>' if safe_subtitle else ''}
            </td>
          </tr>
          <tr>
            <td style="padding:22px 24px 12px 24px;">
              {extra_top_html}
              {body_html}
            </td>
          </tr>
          <tr>
            <td style="padding:14px 24px 18px 24px;background-color:#f8fafc;border-top:1px solid #e2e8f0;font-size:12px;color:#94a3b8;text-align:center;">
              由智能情报助手自动整理推送 · 点击每条右侧「查看原文 ↗」即可直达原始来源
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
):
    """独立逐个发送 HTML+纯文本双格式邮件（支持单/多邮箱，互不可见，杜绝空白邮件）。"""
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

    html_content = render_markdown_to_html(
        md_content,
        title=subject,
        subtitle=subtitle,
        accent_color=accent_color,
        header_emoji=header_emoji,
        extra_top_html=extra_top_html,
    )

    failed = []
    with smtplib.SMTP_SSL(smtp_server, smtp_port) as server:
        server.login(sender, password)
        for receiver in receivers:
            try:
                msg = MIMEMultipart("alternative")
                msg["From"] = formataddr((str(Header(sender_name, "utf-8")), sender))
                msg["To"] = receiver
                msg["Subject"] = Header(subject, "utf-8")
                msg.attach(MIMEText(md_content, "plain", "utf-8"))
                msg.attach(MIMEText(html_content, "html", "utf-8"))
                server.sendmail(sender, [receiver], msg.as_string())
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

    # 1. KPI 图标卡片行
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

    # 2. 每日资讯量水平柱状图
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

    # 3. 板块分布水平条形图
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
