import os
import re
from collections import Counter
from datetime import timedelta

from email_utils import (
    build_weekly_charts_html,
    build_weekly_poster_html,
    call_llm,
    get_beijing_now,
    load_weekly_archives,
    send_html_email,
)

CATEGORY_CONFIGS = {
    "ai": {
        "name": "AI 行业与开发者每周总结", "badge": "AI周刊", "sender_name": "AI 情报周报",
        "receiver_env": "EMAIL_RECEIVER", "accent_color": "#2563eb", "emoji": "🤖",
        "cover_gradient": "linear-gradient(135deg, #0f172a 0%, #1e3a8a 100%)", "pill_bg": "#38bdf8", "pill_color": "#0f172a",
        "role": "资深全球 AI 行业与开发者情报主编",
        "focus": "按 Google AI/OpenAI/Claude、全球热门 AI、中国国内 AI 三条主线，提炼本周最重要的模型发布、工具更新、配额/价格变化、开源爆款与实战避坑。",
        "extra_section": "## 📈 本周技术趋势与下周关注建议",
    },
    "gongkao": {
        "name": "公考与江苏事业编每周时政总结", "badge": "公考周刊", "sender_name": "公考时政周报",
        "receiver_env": "GONGKAO_EMAIL_RECEIVERS", "accent_color": "#b91c1c", "emoji": "🏛️",
        "cover_gradient": "linear-gradient(135deg, #450a0a 0%, #991b1b 100%)", "pill_bg": "#fde047", "pill_color": "#450a0a",
        "role": "资深国考与江苏公考/事业编时政教研专家",
        "focus": "按全国核心时政与江苏公考/事业编专项两条主线，提炼本周最高频的必考政策、重大会议、科技成果、江苏发展动态与招考信息，并归纳本周可直接背诵的考点与申论专题角度。",
        "extra_section": "## 📝 本周必背高频考点 & 申论专题汇总",
    },
    "dingyuxi": {
        "name": "丁禹兮每周追星总结", "badge": "追星周刊", "sender_name": "丁禹兮周报站",
        "receiver_env": "DINGYUXI_EMAIL_RECEIVER", "accent_color": "#7c3aed", "emoji": "✨",
        "cover_gradient": "linear-gradient(135deg, #2e1065 0%, #6d28d9 100%)", "pill_bg": "#f5d0fe", "pill_color": "#2e1065",
        "role": "贴心的丁禹兮追星情报周报编辑",
        "focus": "梳理本周丁禹兮的所有热搜亮点、影视综艺新进展、品牌代言/杂志、工作室营业及粉丝互动，按时间线和主题整理得温馨好查。",
        "extra_section": "## 🗓️ 近期行程预告与追星小贴士",
    },
}


def analyze_archive_stats(records):
    daily_counts, section_counts = [], Counter()
    for date_str, md_text in records:
        day_total, cur_sec = 0, "综合动态"
        for line in md_text.splitlines():
            s = line.strip()
            hm = re.match(r"^#{1,2}\s+(?:[一二三四五六七八九十]+、)?(.+)$", s) or re.match(r"^[一二三四五六七八九十]+、(.+)$", s)
            if hm:
                sec = re.sub(r"[（(].*?[）)]", "", hm.group(1)).strip()
                if sec:
                    cur_sec = sec
            elif re.match(r"^(\d+[.、]|[-*•])\s+", s):
                day_total += 1
                section_counts[cur_sec] += 1
        daily_counts.append((date_str, day_total))
    return daily_counts, dict(section_counts)


def summarize_week(category, cfg, records):
    weekly_raw = "\n\n".join(f"=== {d} 已发日报 ===\n{t[:4500]}" for d, t in records)
    prompt = f"""你是一位{cfg['role']}。当前北京时间是 {get_beijing_now().strftime('%Y-%m-%d %H:%M')}。
以下是过去一周（{records[0][0]} 至 {records[-1][0]}，共 {len(records)} 天）已经推送给用户的每日邮件归档内容：

{weekly_raw}

请基于这些已发内容，整理成一封结构清晰、方便快速检索回查的【{cfg['name']}】（使用标准 Markdown 排版）：
1. **开头速读提示（必须输出）**：第一行必须以 `> 本周速读提示：` 开头，用 2-3 句话高度概括本周最核心的演进主线与亮点。
2. **纯净输出（严禁元注释）**：直接输出正式周报，绝对不要输出任何“注：本周共归档X天…”、“说明：已合并重复…”之类的提示文字。
3. **重点聚焦**：{cfg['focus']}
4. **严格按以下三大板块输出**：
   - `## 🏆 本周核心事件 TOP 榜`（用有序列表 `1. ` 精选本周最重要的 5-8 件事，跨天进展请合并成完整脉络，每条附日期 `[MM-DD]` 与最权威的 `[查看原文](链接)`）
   - `## 📂 本周精选内容速查表`（使用标准 Markdown 表格，列为 `| 日期 | 板块 | 核心要点 | 来源 |`，按主题或时间梳理本周最值得留存查询的 12-18 条重点，来源列写 `[查看原文](链接)`）
   - `{cfg['extra_section']}`（提炼 3-5 条有深度的总结、考点或行动建议）"""
    return call_llm(prompt, temperature=0.3, thinking_max_tokens=32768, fallback_max_tokens=4500)


def run_weekly():
    raw = os.environ.get("WEEKLY_CATEGORIES") or "ai,gongkao,dingyuxi"
    now = get_beijing_now()
    week_range = f"{(now - timedelta(days=6)).strftime('%m-%d')} ~ {now.strftime('%m-%d')}"
    for cat in (c.strip() for c in raw.split(",") if c.strip() in CATEGORY_CONFIGS):
        cfg = CATEGORY_CONFIGS[cat]
        receivers = os.environ.get(cfg["receiver_env"], "").strip()
        if not receivers:
            print(f"[{cat}] 未配置收件人环境变量 {cfg['receiver_env']}，跳过。")
            continue
        records = load_weekly_archives(cat, days=7)
        if not records:
            print(f"[{cat}] 过去 7 天暂无已归档日报，跳过本周总结。")
            continue
        print(f"[{cat}] 读取到 {len(records)} 天归档，开始生成可视化周刊...")
        dc, sc = analyze_archive_stats(records)
        summary = summarize_week(cat, cfg, records)
        poster = build_weekly_poster_html(
            summary, badge_text=cfg["badge"], poster_title=cfg["name"],
            date_range=f"{records[0][0][5:]} ~ {records[-1][0][5:]}",
            daily_counts=dc, section_counts=sc, accent_color=cfg["accent_color"],
            cover_gradient=cfg["cover_gradient"], pill_bg=cfg["pill_bg"], pill_color=cfg["pill_color"],
        )
        send_html_email(
            subject=f"【每周周刊】{cfg['name']} ({week_range})",
            sender_name=cfg["sender_name"], md_content=summary, receivers_raw=receivers,
            accent_color=cfg["accent_color"], header_emoji=cfg["emoji"],
            subtitle=f"统计周期：{records[0][0]} 至 {records[-1][0]} · 涵盖 {len(records)} 期已发日报 · 含数据图表、TOP 重点榜与速查索引",
            extra_top_html=build_weekly_charts_html(dc, sc, accent_color=cfg["accent_color"]),
            enable_poster=True, poster_html_override=poster, header_bg=cfg["cover_gradient"],
            poster_caption="👆 长按或右键可保存「本周复盘周刊」高清长图 · 下方含完整速查索引表与原始出处链接",
        )


if __name__ == "__main__":
    run_weekly()
