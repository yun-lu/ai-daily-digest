import calendar
import concurrent.futures
import html
import json
import os
import re
import ssl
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

# 1. 第一优先级：中国国内官媒直连 RSS（覆盖时政/财经/法治/科技/教育/社会/外交，链接直达国内官网）
DOMESTIC_RSS_FEEDS = {
    "人民网-时政": "http://www.people.com.cn/rss/politics.xml",
    "人民网-财经政策": "http://www.people.com.cn/rss/finance.xml",
    "人民网-法治": "http://www.people.com.cn/rss/legal.xml",
    "人民网-科技": "http://www.people.com.cn/rss/it.xml",
    "人民网-教育": "http://www.people.com.cn/rss/edu.xml",
    "人民网-社会民生": "http://www.people.com.cn/rss/society.xml",
    "人民网-国际外交": "http://www.people.com.cn/rss/world.xml",
    "中新网-时政": "https://www.chinanews.com.cn/rss/china.xml",
    "中新网-财经": "https://www.chinanews.com.cn/rss/finance.xml",
    "中新网-国际": "https://www.chinanews.com.cn/rss/world.xml",
}

# 2. 第一优先级：江苏五大官方/官媒直采 + 新华网科技直采（链接直达国内官网，按 URL 日期严控时效）
DIRECT_NEWS_PAGES = [
    ("人民网-江苏", "http://js.people.com.cn/"),
    ("新华网-江苏", "http://js.news.cn/"),
    ("中国新闻网-江苏", "https://www.js.chinanews.com.cn/"),
    ("中国江苏网", "https://www.jschina.com.cn/"),
    ("江苏省人民政府", "https://www.jiangsu.gov.cn/"),
    ("新华网-科技重器", "http://www.news.cn/tech/"),
]

# 3. 中央人社、江苏省/13市人社局及江苏地方国资委专项巡检（公务员/事业编/国企招聘）
JIANGSU_HRSS_PAGES = [
    ("江苏省人社厅", "https://jshrss.jiangsu.gov.cn/"),
    ("南京市人社局", "https://rsj.nanjing.gov.cn/"),
    ("无锡市人社局", "https://hrss.wuxi.gov.cn/"),
    ("徐州市人社局", "https://hrss.xz.gov.cn/"),
    ("常州市人社局", "https://rsj.changzhou.gov.cn/"),
    ("苏州市人社局", "https://hrss.suzhou.gov.cn/"),
    ("南通市人社局", "https://rsj.nantong.gov.cn/"),
    ("连云港市人社局", "https://rsj.lyg.gov.cn/"),
    ("淮安市人社局", "https://rsj.huaian.gov.cn/"),
    ("盐城市人社局", "https://jsychrss.yancheng.gov.cn/"),
    ("扬州市人社局", "https://hrss.yangzhou.gov.cn/"),
    ("镇江市人社局", "https://hrss.zhenjiang.gov.cn/"),
    ("泰州市人社局", "https://rsj.taizhou.gov.cn/"),
    ("宿迁市人社局", "https://sqhrss.suqian.gov.cn/"),
    # 江苏省国资委及已验证直通的地市国资委官网（用于抓取省属/市属国企招聘公告）
    ("江苏省国资委", "https://jsgzw.jiangsu.gov.cn/"),
    ("南京市国资委", "https://gzw.nanjing.gov.cn/"),
    ("无锡市国资委", "https://gzw.wuxi.gov.cn/"),
    ("徐州市国资委", "https://gzw.xz.gov.cn/"),
    ("南通市国资委", "https://gzw.nantong.gov.cn/"),
    ("淮安市国资委", "https://gzw.huaian.gov.cn/"),
    ("扬州市国资委", "https://gzw.yangzhou.gov.cn/"),
    ("镇江市国资委", "https://gzw.zhenjiang.gov.cn/"),
    ("泰州市国资委", "https://gzw.taizhou.gov.cn/"),
    # 江苏 16 个已验证直通的县级市政府官网（覆盖苏南10县级市 + 苏中苏北6县级市的事业编与县属国企招聘）
    ("昆山市政府", "https://www.ks.gov.cn/"),
    ("江阴市政府", "https://www.jiangyin.gov.cn/"),
    ("张家港市政府", "https://www.zjg.gov.cn/"),
    ("常熟市政府", "https://www.changshu.gov.cn/"),
    ("太仓市政府", "https://www.taicang.gov.cn/"),
    ("宜兴市政府", "https://www.yixing.gov.cn/"),
    ("溧阳市政府", "https://www.liyang.gov.cn/"),
    ("丹阳市政府", "https://www.danyang.gov.cn/"),
    ("句容市政府", "https://www.jurong.gov.cn/"),
    ("扬中市政府", "https://www.yz.gov.cn/"),
    ("如皋市政府", "https://www.rugao.gov.cn/"),
    ("海安市政府", "https://www.haian.gov.cn/"),
    ("仪征市政府", "https://www.yizheng.gov.cn/"),
    ("兴化市政府", "https://www.xinghua.gov.cn/"),
    ("靖江市政府", "https://www.jingjiang.gov.cn/"),
    ("泰兴市政府", "https://www.taixing.gov.cn/"),
    # 江苏 46 个已实测直通的市辖区与县政府官网（覆盖全95区县市中的直连部分，其余33个走定向RSS兜底）
    ("南京秦淮区", "https://www.njqh.gov.cn/"),
    ("南京建邺区", "https://www.njjy.gov.cn/"),
    ("南京鼓楼区", "https://www.njgl.gov.cn/"),
    ("南京栖霞区", "https://www.njqxq.gov.cn/"),
    ("南京雨花台区", "https://www.njyh.gov.cn/"),
    ("南京高淳区", "https://www.njgc.gov.cn/"),
    ("无锡锡山区", "https://www.jsxishan.gov.cn/"),
    ("无锡惠山区", "https://www.huishan.gov.cn/"),
    ("无锡滨湖区", "https://www.wxbh.gov.cn/"),
    ("无锡梁溪区", "https://www.wxlx.gov.cn/"),
    ("无锡新吴区", "https://www.wnd.gov.cn/"),
    ("徐州贾汪区", "https://www.xzjw.gov.cn/"),
    ("常州钟楼区", "https://www.zhonglou.gov.cn/"),
    ("常州新北区", "https://www.cznd.gov.cn/"),
    ("常州武进区", "https://www.wj.gov.cn/"),
    ("常州金坛区", "https://www.jintan.gov.cn/"),
    ("苏州相城区", "https://www.szxc.gov.cn/"),
    ("苏州姑苏区", "https://www.gusu.gov.cn/"),
    ("苏州吴江区", "https://www.wujiang.gov.cn/"),
    ("南通崇川区", "https://www.chongchuan.gov.cn/"),
    ("南通海门区", "https://www.haimen.gov.cn/"),
    ("南通如东县", "https://www.rudong.gov.cn/"),
    ("连云港赣榆区", "https://www.ganyu.gov.cn/"),
    ("连云港灌南县", "https://www.guannan.gov.cn/"),
    ("淮安淮安区", "https://www.zghaq.gov.cn/"),
    ("淮安洪泽区", "https://www.hongze.gov.cn/"),
    ("淮安涟水县", "https://www.lianshui.gov.cn/"),
    ("淮安盱眙县", "https://www.xuyi.gov.cn/"),
    ("淮安金湖县", "https://www.jinhu.gov.cn/"),
    ("盐城亭湖区", "https://www.tinghu.gov.cn/"),
    ("盐城盐都区", "https://www.yandu.gov.cn/"),
    ("盐城大丰区", "https://www.dafeng.gov.cn/"),
    ("盐城响水县", "https://www.xiangshui.gov.cn/"),
    ("盐城滨海县", "https://www.binhai.gov.cn/"),
    ("盐城阜宁县", "https://www.funing.gov.cn/"),
    ("盐城射阳县", "https://www.sheyang.gov.cn/"),
    ("盐城建湖县", "https://www.jianhu.gov.cn/"),
    ("扬州邗江区", "https://www.hj.gov.cn/"),
    ("镇江京口区", "https://www.jingkou.gov.cn/"),
    ("镇江润州区", "https://www.runzhou.gov.cn/"),
    ("镇江丹徒区", "https://www.dantu.gov.cn/"),
    ("泰州海陵区", "https://www.tzhl.gov.cn/"),
    ("泰州姜堰区", "https://www.jiangyan.gov.cn/"),
    ("宿迁宿豫区", "https://www.suyu.gov.cn/"),
    ("宿迁沭阳县", "https://www.shuyang.gov.cn/"),
    ("宿迁泗阳县", "https://www.siyang.gov.cn/"),
]

JIANGSU_HRSS_RSS_FEEDS = {
    "中央人社部与国考局招考": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote('(site:mohrss.gov.cn OR site:scs.gov.cn OR site:sasac.gov.cn) (公务员 OR 事业单位 OR 公开招聘 OR 招录 OR 笔试 OR 面试 OR 拟聘用 OR 拟录用 OR 招聘公告) when:2d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "江苏人社厅及苏南人社局招考": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote('(site:jshrss.jiangsu.gov.cn OR site:rsj.nanjing.gov.cn OR site:hrss.wuxi.gov.cn OR site:hrss.suzhou.gov.cn OR site:rsj.changzhou.gov.cn OR site:hrss.zhenjiang.gov.cn) (公务员 OR 事业单位 OR 公开招聘 OR 招录 OR 笔试 OR 面试 OR 拟聘用 OR 资格复审) when:2d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "苏中苏北人社局招考": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote('(site:rsj.nantong.gov.cn OR site:hrss.yangzhou.gov.cn OR site:rsj.taizhou.gov.cn OR site:hrss.xz.gov.cn OR site:rsj.lyg.gov.cn OR site:rsj.huaian.gov.cn OR site:jsychrss.yancheng.gov.cn OR site:sqhrss.suqian.gov.cn) (公务员 OR 事业单位 OR 公开招聘 OR 招录 OR 笔试 OR 面试 OR 拟聘用 OR 资格复审) when:2d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "海外受限6市政府官网招考兜底": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote('(site:xz.gov.cn OR site:nantong.gov.cn OR site:lyg.gov.cn OR site:yangzhou.gov.cn OR site:zhenjiang.gov.cn OR site:suqian.gov.cn) (公务员招录 OR 事业单位公开招聘 OR 事业编招聘 OR 选调生 OR 拟聘用人员) when:2d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "江苏各级国资委官网国企招聘": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote('(site:jsgzw.jiangsu.gov.cn OR site:gzw.nanjing.gov.cn OR site:gzw.suzhou.gov.cn OR site:gzw.wuxi.gov.cn OR site:gzw.changzhou.gov.cn OR site:gzw.nantong.gov.cn OR site:gzw.xz.gov.cn OR site:gzw.yangzhou.gov.cn OR site:gzw.taizhou.gov.cn OR site:gzw.zhenjiang.gov.cn OR site:gzw.huaian.gov.cn OR site:gzw.yancheng.gov.cn OR site:gzw.lyg.gov.cn OR site:gzw.suqian.gov.cn) (招聘 OR 公开招聘 OR 社会招聘 OR 校园招聘 OR 选聘 OR 拟录用 OR 拟聘用) when:2d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "江苏地方国企招聘动态": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote('(江苏 OR 南京 OR 苏州 OR 无锡 OR 常州 OR 南通 OR 徐州 OR 扬州 OR 盐城 OR 泰州 OR 镇江 OR 淮安 OR 连云港 OR 宿迁) (国企 OR 城投 OR 国控 OR 交投 OR 省属企业 OR 市属国企) (公开招聘 OR 招聘公告 OR 社会招聘 OR 校园招聘 OR 拟录用) when:2d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "江苏21县级市招考与国企招聘": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote('(昆山 OR 江阴 OR 张家港 OR 常熟 OR 太仓 OR 宜兴 OR 溧阳 OR 丹阳 OR 句容 OR 扬中 OR 启东 OR 如皋 OR 海安 OR 仪征 OR 高邮 OR 东台 OR 兴化 OR 靖江 OR 泰兴 OR 新沂 OR 邳州) (公开招聘 OR 招聘公告 OR 事业单位 OR 国企招聘 OR 城投 OR 国控) when:2d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "其余5县级市官网招考兜底": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote('(site:qidong.gov.cn OR site:gaoyou.gov.cn OR site:dongtai.gov.cn OR site:xy.gov.cn OR site:pz.gov.cn) (公开招聘 OR 招聘公告 OR 事业单位 OR 国企 OR 招录) when:3d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "苏南其余区县国企与招考兜底": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote('(玄武区 OR 浦口区 OR 江宁区 OR 六合区 OR 溧水区 OR 天宁区 OR 虎丘区 OR 苏州高新区 OR 吴中区) (国企 OR 城投 OR 国控 OR 交投 OR 国资 OR 公开招聘 OR 事业单位) when:2d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "苏中苏北其余区县国企与招考兜底": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote('(徐州鼓楼区 OR 云龙区 OR 泉山区 OR 铜山区 OR 丰县 OR 沛县 OR 睢宁县 OR 南通通州区 OR 连云区 OR 海州区 OR 东海县 OR 灌云县 OR 淮阴区 OR 清江浦区 OR 广陵区 OR 江都区 OR 宝应县 OR 高港区 OR 宿城区 OR 泗洪县) (国企 OR 城投 OR 国控 OR 交投 OR 国资 OR 公开招聘 OR 事业单位) when:2d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
}

EXAM_NOTICE_RE = re.compile(
    r"(公务员|事业单位|事业编|公开招聘|社会招聘|校园招聘|招聘公告|人才招聘|国企招聘|省属企业|市属国企|选聘|招录|选调生|笔试|面试|资格复审|拟聘用|拟录用|人事考试|体检|考察|三支一扶|校招|社招)"
)

# 4. 辅助兜底源（Google News 仅在国内直采条数不足时少量补充，不喧宾夺主）
AUXILIARY_RSS_FEEDS = {
    "半月谈/求是/光明网(辅助)": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote('(半月谈 OR 求是 OR 光明日报 OR 学习强国) (时政 OR 评论) when:1d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
    "国际视角辅助(涉华外交/经贸)": (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote('中国 (外交 OR 经贸 OR 国际合作) when:1d')}"
        "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    ),
}

USER_AGENT = "Mozilla/5.0 (compatible; GongkaoDailyDigest/1.0)"
HTML_TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")


def clean_summary(raw_html, max_len=100):
    """剥离 HTML 标签与多余空白，极致节省 DeepSeek 输入 Token"""
    text = HTML_TAG_RE.sub(" ", raw_html or "")
    text = html.unescape(text)
    text = WHITESPACE_RE.sub(" ", text).strip()
    return text[:max_len]


def fetch_json(url, timeout=8):
    raw = fetch_url_bytes(
        url, headers={"User-Agent": USER_AGENT}, timeout=timeout, fallback_cn_proxy=True
    )
    return json.loads(raw.decode("utf-8", errors="ignore"))


def fetch_weibo_hot(limit=20):
    """抓取微博热搜前 N 条（主源 60s API，备用 UAPIs）"""
    try:
        data = fetch_json("https://60s.viki.moe/v2/weibo")
        items = data.get("data", [])[:limit]
        lines = []
        for idx, item in enumerate(items, 1):
            title = item.get("title", "").strip()
            link = item.get("link", "")
            if title:
                lines.append(f"- [微博热搜#{idx}] {title} | {link}")
        if lines:
            return lines
    except Exception as e:
        print(f"抓取微博热搜(主源)失败: {e}")

    try:
        data = fetch_json("https://uapis.cn/api/v1/misc/hotboard?type=weibo")
        items = data.get("list", [])[:limit]
        lines = []
        for item in items:
            title = item.get("title", "").strip()
            idx = item.get("index", "")
            link = item.get("url", "")
            if title:
                lines.append(f"- [微博热搜#{idx}] {title} | {link}")
        return lines
    except Exception as e:
        print(f"抓取微博热搜(备用源)失败: {e}")
        return []


def fetch_60s_daily():
    """抓取每日 60 秒读懂世界（高密度国内/国际当日要闻汇总，极省 Token）"""
    try:
        data = fetch_json("https://60s.viki.moe/v2/60s")
        info = data.get("data", {})
        date_str = info.get("date", "今日")
        news_list = info.get("news", [])[:15]
        return [f"- [每日60秒要闻|{date_str}] {item}" for item in news_list if item]
    except Exception as e:
        print(f"抓取每日60秒失败: {e}")
        return []


def fetch_baidu_hot(limit=12):
    """抓取百度热搜前 N 条作为国内社会/时政热点补充"""
    try:
        data = fetch_json("https://uapis.cn/api/v1/misc/hotboard?type=baidu")
        items = data.get("list", [])[:limit]
        lines = []
        for item in items:
            title = item.get("title", "").strip()
            idx = item.get("index", "")
            link = item.get("url", "")
            if title:
                lines.append(f"- [百度热搜#{idx}] {title} | {link}")
        return lines
    except Exception as e:
        print(f"抓取百度热搜失败: {e}")
        return []


def _collect_rss(feeds, cutoff_time, beijing_tz, seen_titles, max_per_feed, max_items):
    items = []
    for source_name, url in feeds.items():
        if len(items) >= max_items:
            break
        try:
            feed = parse_feed_with_cn_fallback(url, user_agent=USER_AGENT)
            count = 0
            for entry in feed.entries:
                if count >= max_per_feed or len(items) >= max_items:
                    break

                published_parsed = entry.get("published_parsed")
                if not published_parsed:
                    continue

                pub_dt = datetime.fromtimestamp(
                    calendar.timegm(published_parsed), tz=timezone.utc
                )
                if pub_dt < cutoff_time:
                    continue

                title = WHITESPACE_RE.sub(" ", entry.get("title", "无标题")).strip()
                norm_title = title[:24]
                if norm_title in seen_titles:
                    continue
                seen_titles.add(norm_title)

                pub_bj = pub_dt.astimezone(beijing_tz).strftime("%m-%d %H:%M")
                link = entry.get("link", "")
                summary = clean_summary(entry.get("summary", ""), max_len=100)
                items.append(
                    f"- [{source_name}|{pub_bj}] {title} | {link}"
                    + (f" | {summary}" if summary else "")
                )
                count += 1
        except Exception as e:
            print(f"抓取失败 {source_name}: {e}")
    return items


def fetch_direct_official_pages(seen_titles, max_per_site=15, max_total=80):
    """直接抓取江苏五大官媒/政府官网与新华网科技频道，按 URL 日期严控近 2 天时效，输出真实国内直连 URL"""
    beijing_now = datetime.now(timezone.utc) + timedelta(hours=8)
    valid_dates = set()
    for delta in (0, 1):
        d = beijing_now - timedelta(days=delta)
        valid_dates.add(d.strftime("%Y%m%d"))
        valid_dates.add(d.strftime("%Y/%m%d"))
        valid_dates.add(d.strftime("%Y/%m/%d"))
        valid_dates.add(d.strftime("%Y-%m-%d"))

    results = []
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        )
    }

    for source_name, base_url in DIRECT_NEWS_PAGES:
        if len(results) >= max_total:
            break
        try:
            raw = fetch_url_bytes(
                base_url,
                headers=headers,
                timeout=10,
                verify_ssl=False,
                fallback_cn_proxy=True,
            )
            page_html = raw.decode("utf-8", errors="ignore")
            if "江苏" not in page_html:
                page_html = raw.decode("gb18030", errors="ignore")

            count = 0
            for href, raw_title in re.findall(
                r'<a[^>]+href="([^"]+)"[^>]*>([^<]{8,55})</a>', page_html
            ):
                if count >= max_per_site or len(results) >= max_total:
                    break
                href = href.strip()
                if not href or href.startswith(("javascript:", "#")):
                    continue

                # 补全相对路径为完整国内直连 URL
                full_url = urllib.parse.urljoin(base_url, href)
                # 仅保留 URL 中明确带今天或昨天日期的新鲜稿件，彻底挡掉页面固定栏目旧闻
                matched_date = next((d for d in valid_dates if d in full_url), None)
                if not matched_date:
                    continue

                title = html.unescape(WHITESPACE_RE.sub(" ", raw_title)).strip()
                if len(title) < 8:
                    continue
                norm_title = title[:20]
                if norm_title in seen_titles:
                    continue
                seen_titles.add(norm_title)

                date_tag = beijing_now.strftime("%m-%d")
                if (beijing_now - timedelta(days=1)).strftime("%Y%m%d") in full_url or (
                    beijing_now - timedelta(days=1)
                ).strftime("%Y/%m%d") in full_url:
                    date_tag = (beijing_now - timedelta(days=1)).strftime("%m-%d")

                results.append(f"- [{source_name}|{date_tag}] {title} | {full_url}")
                count += 1
        except Exception as e:
            print(f"直采 {source_name} 失败: {e}")

    return results


def _fetch_gov_html(url, headers, timeout=8, ssl_ctx=None, proxy_url=""):
    """抓取政务官网 HTML：优先走国内云服务器隧道，隧道不可用时自动降级直连"""
    return fetch_url_bytes(
        url,
        headers=headers,
        timeout=timeout,
        verify_ssl=False,
        prefer_cn_proxy=bool(proxy_url),
        fallback_cn_proxy=True,
    )


def fetch_jiangsu_hrss_notices(seen_titles, hours=48, max_per_site=5, max_total=30):
    """专项巡检江苏省人社厅及13个设区市人社局官网，抓取近 48 小时公务员/事业编招考更新"""
    beijing_now = datetime.now(timezone.utc) + timedelta(hours=8)
    valid_dates = set()
    for delta in (0, 1):
        d = beijing_now - timedelta(days=delta)
        for fmt in ("%Y%m%d", "%Y/%m%d", "%Y/%m/%d", "%Y-%m-%d"):
            valid_dates.add(d.strftime(fmt))
        valid_dates.add(f"{d.year}/{d.month}/{d.day}")

    results = []
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
    }
    # 部分地市级政府官网使用国内自签或中间证书链，公开只读抓取时放宽校验避免误报失败
    ssl_ctx = ssl._create_unverified_context()
    proxy_url = os.environ.get("CN_PROXY_URL", "").strip()
    mode_label = "国内云服务器隧道" if proxy_url else "GitHub直连"
    ok_bureaus = []
    skipped_bureaus = []

    # 1. 并发直连巡检江苏省/13市人社 + 省市国资委 + 62个已验证直通的县级市/区县政府官网（16线程约8-12秒完成）
    def _patrol_one(item):
        bureau_name, base_url = item
        try:
            raw = _fetch_gov_html(
                base_url,
                headers={**headers, "Referer": base_url},
                timeout=6,
                ssl_ctx=ssl_ctx,
                proxy_url=proxy_url,
            )
            page_html = raw.decode("utf-8", errors="ignore")
            if (
                "人社" not in page_html
                and "人事" not in page_html
                and "国资" not in page_html
                and "政府" not in page_html
                and "招聘" not in page_html
            ):
                page_html = raw.decode("gb18030", errors="ignore")

            local_hits = []
            for a_tag, raw_inner in re.findall(r"(<a\b[^>]+>)([^<]{4,100})</a>", page_html):
                if len(local_hits) >= max_per_site:
                    break
                href_m = re.search(r'href="([^"]+)"', a_tag)
                if not href_m:
                    continue
                href = href_m.group(1).strip()
                if not href or href.startswith(("javascript:", "#")):
                    continue

                full_url = urllib.parse.urljoin(base_url, href)
                if not any(d in full_url for d in valid_dates):
                    continue

                # 优先取完整 title 属性，避免官网首页截断的锚文本
                title_m = re.search(r'title="([^"]{6,120})"', a_tag)
                raw_title = title_m.group(1) if title_m else raw_inner
                title = html.unescape(WHITESPACE_RE.sub(" ", raw_title)).strip()
                if len(title) < 8 or not EXAM_NOTICE_RE.search(title):
                    continue

                date_tag = beijing_now.strftime("%m-%d")
                yest = beijing_now - timedelta(days=1)
                if (
                    yest.strftime("%Y%m%d") in full_url
                    or yest.strftime("%Y/%m/%d") in full_url
                    or yest.strftime("%Y-%m-%d") in full_url
                ):
                    date_tag = yest.strftime("%m-%d")

                local_hits.append((title, f"- [官方招考巡检|{bureau_name}|{date_tag}] {title} | {full_url}"))
            return bureau_name, True, local_hits, None
        except Exception as e:
            return bureau_name, False, [], e

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as executor:
        for bureau_name, ok, local_hits, err in executor.map(_patrol_one, JIANGSU_HRSS_PAGES):
            if ok:
                ok_bureaus.append(bureau_name)
                for title, line in local_hits:
                    if len(results) >= max_total:
                        break
                    norm_title = title[:22]
                    if norm_title in seen_titles:
                        continue
                    seen_titles.add(norm_title)
                    results.append(line)
            else:
                skipped_bureaus.append(bureau_name)
                print(f"巡检 {bureau_name} 直连跳过（将走官网RSS兜底）: {err}")

    print(
        f"江苏人社/国资委/县级市官网巡检完成（模式：{mode_label}）：共 {len(JIANGSU_HRSS_PAGES)} 个，"
        f"直连成功 {len(ok_bureaus)} 个，直连跳过 {len(skipped_bureaus)} 个"
        + (f"（跳过：{'、'.join(skipped_bureaus)}）" if skipped_bureaus else "（全部直通）")
    )

    # 2. 结合人社局官网定向 RSS 兜底（覆盖前端动态渲染的省厅/地市人社栏目）
    cutoff_time = datetime.now(timezone.utc) - timedelta(hours=hours)
    beijing_tz = timezone(timedelta(hours=8))
    for source_name, url in JIANGSU_HRSS_RSS_FEEDS.items():
        if len(results) >= max_total:
            break
        try:
            feed = parse_feed_with_cn_fallback(url, user_agent=USER_AGENT)
            count = 0
            for entry in feed.entries:
                if count >= 10 or len(results) >= max_total:
                    break
                published_parsed = entry.get("published_parsed")
                if not published_parsed:
                    continue
                pub_dt = datetime.fromtimestamp(
                    calendar.timegm(published_parsed), tz=timezone.utc
                )
                if pub_dt < cutoff_time:
                    continue

                title = WHITESPACE_RE.sub(" ", entry.get("title", "")).strip()
                if len(title) < 8 or not EXAM_NOTICE_RE.search(title):
                    continue
                norm_title = title[:22]
                if norm_title in seen_titles:
                    continue
                seen_titles.add(norm_title)

                pub_bj = pub_dt.astimezone(beijing_tz).strftime("%m-%d %H:%M")
                link = entry.get("link", "")
                results.append(f"- [官方招考巡检|{source_name}|{pub_bj}] {title} | {link}")
                count += 1
        except Exception as e:
            print(f"巡检 {source_name} 跳过: {e}")

    return results


def fetch_recent_news(hours=24, max_per_feed=15, max_domestic_posts=120):
    """以中国国内官媒直连信源为主全面抓取过去 24 小时考公时政，并专项巡检江苏省及13市人社局招考动态"""
    cutoff_time = datetime.now(timezone.utc) - timedelta(hours=hours)
    beijing_tz = timezone(timedelta(hours=8))
    seen_titles = set()

    # 1. 全国官媒直连 RSS（人民网 7 频道 + 中新网 3 频道）
    domestic_rss = _collect_rss(
        DOMESTIC_RSS_FEEDS,
        cutoff_time,
        beijing_tz,
        seen_titles,
        max_per_feed=max_per_feed,
        max_items=max_domestic_posts,
    )

    # 2. 江苏五大官媒/政府官网 + 新华网科技直采（纯国内直连 URL）
    direct_pages = fetch_direct_official_pages(seen_titles, max_per_site=15, max_total=80)

    # 3. 中央人社、江苏省/13市人社局、国资委及全95区县市招考/国企招聘专项巡检（近 48 小时）
    hrss_notices = fetch_jiangsu_hrss_notices(seen_titles, hours=48, max_per_site=5, max_total=60)

    # 4. 国内高密度热榜与要闻汇总：每日 60 秒 + 微博热搜 + 百度热搜
    daily_60s = fetch_60s_daily()
    weibo_hot = fetch_weibo_hot(limit=15)
    baidu_hot = fetch_baidu_hot(limit=15)

    # 5. 理论评论与涉华国际仅作少量辅助（最多各 3 条）
    aux_rss = _collect_rss(
        AUXILIARY_RSS_FEEDS,
        cutoff_time,
        beijing_tz,
        seen_titles,
        max_per_feed=3,
        max_items=6,
    )

    collected = domestic_rss + direct_pages + daily_60s + weibo_hot + baidu_hot + aux_rss
    print(
        f"共抓取全国官媒 RSS {len(domestic_rss)} 条，江苏及科技官媒直采 {len(direct_pages)} 条，"
        f"人社及国资委招考巡检 {len(hrss_notices)} 条，每日60秒 {len(daily_60s)} 条，"
        f"微博热搜 {len(weibo_hot)} 条，百度热搜 {len(baidu_hot)} 条，辅助源 {len(aux_rss)} 条"
    )

    hrss_block = (
        "\n".join(hrss_notices)
        if hrss_notices
        else "（本次巡检近48小时暂未发现新增公务员/事业编/国企招聘公告）"
    )
    return "\n".join(collected) + "\n\n=== 中央人社、江苏人社及国资委招考招聘专项巡检结果 ===\n" + hrss_block


def summarize_with_ai(raw_news):
    """调用大模型提炼国考与江苏公考/事业编高含金量时政考点"""
    if not raw_news.strip():
        return "过去 24 小时内暂无重点公考时政新动态。"

    beijing_now = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime(
        "%Y-%m-%d %H:%M"
    )

    base_url = os.environ.get("LLM_BASE_URL") or "https://api.openai.com/v1"
    client = OpenAI(
        api_key=os.environ["LLM_API_KEY"],
        base_url=base_url,
    )

    prompt = f"""你是一位拥有 15 年命题研究经验的中国公务员考试（国考）与江苏省公务员考试（苏考）/江苏事业单位考试（公共基础知识）首席时政教研专家。当前北京时间是 {beijing_now}。
以下是过去 24 小时内抓取到的中国国内权威官媒（人民网/中新网/新华网）、江苏五大官方媒体、政务动态、热搜要闻，以及**中央人社部、江苏省/各市人社局及江苏地方国资委官网招考招聘专项巡检结果**：

{raw_news}

请严格按照**公考命题标准**，整理成一份**信息全面、考点精准、适合备考积累与核查**的【公考时政日报】（使用标准 Markdown 排版）：
1. **开头速读提示（必须输出）**：第一行必须以 `> 速读提示：` 开头，用 2-3 句话点出今天全国与江苏最可能进考卷的 3 个核心命题热点（若有人社局新招考公告也顺带提醒）。
2. **严格按公考标准筛选（宁缺非考点，全面留真考点）**：
   - **必留高价值考点**：中央重大会议与高层讲话/重要文章、国务院及各部委新出台的政策/条例/法律法规、宏观经济与民生关键数据、大国重器与“首台/首套/首次/全球最大”科技突破、重要多边/元首外交、江苏省委省政府部署、长三角一体化、江苏新质生产力、以及江苏省和各市人社局发布的公务员/事业编招考公告。
   - **坚决剔除无关噪音**：普通地方文旅宣传、一般性治安案件/事故、娱乐八卦、纯商业促销、与华无关的国外花边新闻；同类新闻合并去重，优先保留国内官媒直连原文链接。
3. **条目统一考公化写法**：
   - 每条严格采用 `1. [MM-DD HH:MM] **[考向标签] 核心事件/文件全称**：用 1-2 句精炼的考点化语言概括（准确写出发布主体、法规/文件全称、关键数字与核心提法） [查看原文](完整链接)`。
   - **考向标签规则（非常重要）**：标签必须精准反映该条新闻的**具体考点领域**，从 `[政治理论]` `[政策法规]` `[经济民生]` `[科技常识]` `[社会治理]` `[大国外交]` `[文化教育]` 中选用（第四板块招考招聘用 `[中央公考/事业编]` `[江苏公务员]` `[江苏事业编]` `[江苏国企招聘]` `[选调/三支一扶]`）。
   - **严禁在江苏板块每条前面写 `[江苏考情]`**！“江苏考情分析”是你用来筛选素材的内在标准，不要把 `[江苏考情]` 当成标签印在条目前面，江苏板块同样必须按内容标注 `[政策法规]` `[经济民生]` `[科技常识]` `[社会治理]` `[政治理论]` 等具体标签，让读者一眼抓住重点。
   - **标题完整清晰**：核心事件/文件全称必须完整明确（约 12-35 字），严禁出现只有三四个字（如“江苏公安”）的残缺标题。
4. **纯净输出（严禁任何元注释）**：直接输出正式日报，绝对不要写任何“说明：已剔除…”、“注：共XX条，未凑数”等自言自语。
5. **全面覆盖六大备考板块**：
   - `## 一、中央高层与政策法规`（精选 10-14 条：重大会议、领导人重要活动与讲话、国务院及部委新政、重要法律法规与条例）
   - `## 二、经济民生、科技重器与大国外交`（精选 10-14 条：宏观经济数据与产业政策、重大科技首创与工程突破、教育医疗养老民生新规、重要涉华外交与国际合作）
   - `## 三、江苏公考与事业编专项热点`（精选 12-16 条：江苏省委省政府部署、江苏经济大省挑大梁与新质生产力、长三角一体化、江苏地方法规与民生实事；每条必须使用 `[政策法规]` `[经济民生]` `[科技常识]` `[社会治理]` 等具体考向标签，禁止写 `[江苏考情]`）
   - `## 四、中央人社、江苏人社及国资委招考招聘更新`（专门汇总「中央人社、江苏人社及国资委招考招聘专项巡检结果」中真正与**中央/国家公务员与事业单位招考、江苏省及各市公务员/事业编招聘、江苏省属及地市属国企社会/校园招聘、笔试/面试/资格复审/拟聘用公示**相关的最新公告，标明地区/机构与考种标签并附官方原文链接；**剔除国资委普通的会议/培训/党建新闻**；若今日巡检确无新增招考招聘公告，则仅输出一行：`1. 今日中央人社、江苏各级人社及国资委官网暂无新增公务员/事业编/国企招考招聘公告更新。`）
   - `## 五、行测常识 & 公基必背考点速记`（提炼 6-8 条可直接背诵的高频考点，格式为 `1. **【考点类别】**：一句话精准记忆点（含全称/数字/首创亮点）`）
   - `## 六、申论规范表达 & 写作素材库`（提炼 3 条可直接写入申论大作文或对策题的规范表述，格式为 `1. **【适用主题】**：规范金句表述 + 今日对应案例支撑`）"""

    return call_llm_with_thinking(
        client=client,
        model=os.environ.get("LLM_MODEL") or "gpt-4o-mini",
        prompt=prompt,
        base_url=base_url,
        temperature=0.3,
        thinking_max_tokens=32768,
        fallback_max_tokens=6000,
    )


def send_email(content):
    """通过 SMTP 逐个独立发送美化 HTML 邮件（互不可见、互不干扰），并归档供每周总结使用"""
    beijing_now = datetime.now(timezone.utc) + timedelta(hours=8)
    beijing_date = beijing_now.strftime("%Y-%m-%d")
    subject = f"【公考时政日报】国考 & 江苏公考/事业编热点 ({beijing_date})"

    send_html_email(
        subject=subject,
        sender_name="公考时政助手",
        md_content=content,
        receivers_raw=os.environ["GONGKAO_EMAIL_RECEIVERS"],
        accent_color="#b91c1c",
        header_emoji="🏛️",
        subtitle=f"{beijing_date} · 北京时间 {beijing_now.strftime('%H:%M')} 推送 · 国考 / 苏考 / 江苏事业编时政精选",
        enable_poster=True,
        poster_badge="公考早报",
        poster_title="公考时政日报",
        poster_bg_gradient="linear-gradient(180deg, #fde8e8 0%, #fdf4f2 50%, #fffaf9 100%)",
    )
    save_daily_archive("gongkao", content, date_str=beijing_date)


if __name__ == "__main__":
    news = fetch_recent_news(hours=24)
    digest = summarize_with_ai(news)
    send_email(digest)
