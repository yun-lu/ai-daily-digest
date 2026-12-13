import calendar
import concurrent.futures
import os
import re
import urllib.parse
from datetime import datetime, timedelta, timezone

from email_utils import (
    BEIJING_TZ,
    DEFAULT_UA,
    call_llm,
    clean_text,
    fetch_hot_board,
    fetch_json,
    fetch_url_bytes,
    get_beijing_now,
    gnews_url,
    parse_feed_with_cn_fallback,
    save_daily_archive,
    send_html_email,
)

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
DIRECT_NEWS_PAGES = [
    ("人民网-江苏", "http://js.people.com.cn/"), ("新华网-江苏", "http://js.news.cn/"),
    ("中国新闻网-江苏", "https://www.js.chinanews.com.cn/"), ("中国江苏网", "https://www.jschina.com.cn/"),
    ("江苏省人民政府", "https://www.jiangsu.gov.cn/"), ("新华网-科技重器", "http://www.news.cn/tech/"),
]

# 江苏省/13市人社(14) + 省市国资委(9) + 实测直通的62个县级市/区县政府官网 = 85个直连巡检官网
_PORTAL_SPECS = (
    "江苏省人社厅=jshrss.jiangsu.gov.cn 南京市人社局=rsj.nanjing.gov.cn 无锡市人社局=hrss.wuxi.gov.cn "
    "徐州市人社局=hrss.xz.gov.cn 常州市人社局=rsj.changzhou.gov.cn 苏州市人社局=hrss.suzhou.gov.cn "
    "南通市人社局=rsj.nantong.gov.cn 连云港市人社局=rsj.lyg.gov.cn 淮安市人社局=rsj.huaian.gov.cn "
    "盐城市人社局=jsychrss.yancheng.gov.cn 扬州市人社局=hrss.yangzhou.gov.cn 镇江市人社局=hrss.zhenjiang.gov.cn "
    "泰州市人社局=rsj.taizhou.gov.cn 宿迁市人社局=sqhrss.suqian.gov.cn "
    "江苏省国资委=jsgzw.jiangsu.gov.cn 南京市国资委=gzw.nanjing.gov.cn 无锡市国资委=gzw.wuxi.gov.cn "
    "徐州市国资委=gzw.xz.gov.cn 南通市国资委=gzw.nantong.gov.cn 淮安市国资委=gzw.huaian.gov.cn "
    "扬州市国资委=gzw.yangzhou.gov.cn 镇江市国资委=gzw.zhenjiang.gov.cn 泰州市国资委=gzw.taizhou.gov.cn "
    "昆山市政府=www.ks.gov.cn 江阴市政府=www.jiangyin.gov.cn 张家港市政府=www.zjg.gov.cn "
    "常熟市政府=www.changshu.gov.cn 太仓市政府=www.taicang.gov.cn 宜兴市政府=www.yixing.gov.cn "
    "溧阳市政府=www.liyang.gov.cn 丹阳市政府=www.danyang.gov.cn 句容市政府=www.jurong.gov.cn "
    "扬中市政府=www.yz.gov.cn 如皋市政府=www.rugao.gov.cn 海安市政府=www.haian.gov.cn "
    "仪征市政府=www.yizheng.gov.cn 兴化市政府=www.xinghua.gov.cn 靖江市政府=www.jingjiang.gov.cn "
    "泰兴市政府=www.taixing.gov.cn 南京秦淮区=www.njqh.gov.cn 南京建邺区=www.njjy.gov.cn "
    "南京鼓楼区=www.njgl.gov.cn 南京栖霞区=www.njqxq.gov.cn 南京雨花台区=www.njyh.gov.cn "
    "南京高淳区=www.njgc.gov.cn 无锡锡山区=www.jsxishan.gov.cn 无锡惠山区=www.huishan.gov.cn "
    "无锡滨湖区=www.wxbh.gov.cn 无锡梁溪区=www.wxlx.gov.cn 无锡新吴区=www.wnd.gov.cn "
    "徐州贾汪区=www.xzjw.gov.cn 常州钟楼区=www.zhonglou.gov.cn 常州新北区=www.cznd.gov.cn "
    "常州武进区=www.wj.gov.cn 常州金坛区=www.jintan.gov.cn 苏州相城区=www.szxc.gov.cn "
    "苏州姑苏区=www.gusu.gov.cn 苏州吴江区=www.wujiang.gov.cn 南通崇川区=www.chongchuan.gov.cn "
    "南通海门区=www.haimen.gov.cn 南通如东县=www.rudong.gov.cn 连云港赣榆区=www.ganyu.gov.cn "
    "连云港灌南县=www.guannan.gov.cn 淮安淮安区=www.zghaq.gov.cn 淮安洪泽区=www.hongze.gov.cn "
    "淮安涟水县=www.lianshui.gov.cn 淮安盱眙县=www.xuyi.gov.cn 淮安金湖县=www.jinhu.gov.cn "
    "盐城亭湖区=www.tinghu.gov.cn 盐城盐都区=www.yandu.gov.cn 盐城大丰区=www.dafeng.gov.cn "
    "盐城响水县=www.xiangshui.gov.cn 盐城滨海县=www.binhai.gov.cn 盐城阜宁县=www.funing.gov.cn "
    "盐城射阳县=www.sheyang.gov.cn 盐城建湖县=www.jianhu.gov.cn 扬州邗江区=www.hj.gov.cn "
    "镇江京口区=www.jingkou.gov.cn 镇江润州区=www.runzhou.gov.cn 镇江丹徒区=www.dantu.gov.cn "
    "泰州海陵区=www.tzhl.gov.cn 泰州姜堰区=www.jiangyan.gov.cn 宿迁宿豫区=www.suyu.gov.cn "
    "宿迁沭阳县=www.shuyang.gov.cn 宿迁泗阳县=www.siyang.gov.cn"
)
JIANGSU_HRSS_PAGES = [(n, f"https://{h}/") for n, h in (p.split("=") for p in _PORTAL_SPECS.split())]

JIANGSU_HRSS_RSS_FEEDS = {
    "中央人社部与国考局招考": gnews_url("(site:mohrss.gov.cn OR site:scs.gov.cn OR site:sasac.gov.cn) (公务员 OR 事业单位 OR 公开招聘 OR 招录 OR 笔试 OR 面试 OR 拟聘用 OR 拟录用 OR 招聘公告) when:2d"),
    "江苏人社厅及苏南人社局招考": gnews_url("(site:jshrss.jiangsu.gov.cn OR site:rsj.nanjing.gov.cn OR site:hrss.wuxi.gov.cn OR site:hrss.suzhou.gov.cn OR site:rsj.changzhou.gov.cn OR site:hrss.zhenjiang.gov.cn) (公务员 OR 事业单位 OR 公开招聘 OR 招录 OR 笔试 OR 面试 OR 拟聘用 OR 资格复审) when:2d"),
    "苏中苏北人社局招考": gnews_url("(site:rsj.nantong.gov.cn OR site:hrss.yangzhou.gov.cn OR site:rsj.taizhou.gov.cn OR site:hrss.xz.gov.cn OR site:rsj.lyg.gov.cn OR site:rsj.huaian.gov.cn OR site:jsychrss.yancheng.gov.cn OR site:sqhrss.suqian.gov.cn) (公务员 OR 事业单位 OR 公开招聘 OR 招录 OR 笔试 OR 面试 OR 拟聘用 OR 资格复审) when:2d"),
    "海外受限6市政府官网招考兜底": gnews_url("(site:xz.gov.cn OR site:nantong.gov.cn OR site:lyg.gov.cn OR site:yangzhou.gov.cn OR site:zhenjiang.gov.cn OR site:suqian.gov.cn) (公务员招录 OR 事业单位公开招聘 OR 事业编招聘 OR 选调生 OR 拟聘用人员) when:2d"),
    "江苏各级国资委官网国企招聘": gnews_url("(site:jsgzw.jiangsu.gov.cn OR site:gzw.nanjing.gov.cn OR site:gzw.suzhou.gov.cn OR site:gzw.wuxi.gov.cn OR site:gzw.changzhou.gov.cn OR site:gzw.nantong.gov.cn OR site:gzw.xz.gov.cn OR site:gzw.yangzhou.gov.cn OR site:gzw.taizhou.gov.cn OR site:gzw.zhenjiang.gov.cn OR site:gzw.huaian.gov.cn OR site:gzw.yancheng.gov.cn OR site:gzw.lyg.gov.cn OR site:gzw.suqian.gov.cn) (招聘 OR 公开招聘 OR 社会招聘 OR 校园招聘 OR 选聘 OR 拟录用 OR 拟聘用) when:2d"),
    "江苏地方国企招聘动态": gnews_url("(江苏 OR 南京 OR 苏州 OR 无锡 OR 常州 OR 南通 OR 徐州 OR 扬州 OR 盐城 OR 泰州 OR 镇江 OR 淮安 OR 连云港 OR 宿迁) (国企 OR 城投 OR 国控 OR 交投 OR 省属企业 OR 市属国企) (公开招聘 OR 招聘公告 OR 社会招聘 OR 校园招聘 OR 拟录用) when:2d"),
    "江苏21县级市招考与国企招聘": gnews_url("(昆山 OR 江阴 OR 张家港 OR 常熟 OR 太仓 OR 宜兴 OR 溧阳 OR 丹阳 OR 句容 OR 扬中 OR 启东 OR 如皋 OR 海安 OR 仪征 OR 高邮 OR 东台 OR 兴化 OR 靖江 OR 泰兴 OR 新沂 OR 邳州) (公开招聘 OR 招聘公告 OR 事业单位 OR 国企招聘 OR 城投 OR 国控) when:2d"),
    "其余5县级市官网招考兜底": gnews_url("(site:qidong.gov.cn OR site:gaoyou.gov.cn OR site:dongtai.gov.cn OR site:xy.gov.cn OR site:pz.gov.cn) (公开招聘 OR 招聘公告 OR 事业单位 OR 国企 OR 招录) when:3d"),
    "苏南其余区县国企与招考兜底": gnews_url("(玄武区 OR 浦口区 OR 江宁区 OR 六合区 OR 溧水区 OR 天宁区 OR 虎丘区 OR 苏州高新区 OR 吴中区) (国企 OR 城投 OR 国控 OR 交投 OR 国资 OR 公开招聘 OR 事业单位) when:2d"),
    "苏中苏北其余区县国企与招考兜底": gnews_url("(徐州鼓楼区 OR 云龙区 OR 泉山区 OR 铜山区 OR 丰县 OR 沛县 OR 睢宁县 OR 南通通州区 OR 连云区 OR 海州区 OR 东海县 OR 灌云县 OR 淮阴区 OR 清江浦区 OR 广陵区 OR 江都区 OR 宝应县 OR 高港区 OR 宿城区 OR 泗洪县) (国企 OR 城投 OR 国控 OR 交投 OR 国资 OR 公开招聘 OR 事业单位) when:2d"),
}
AUXILIARY_RSS_FEEDS = {
    "半月谈/求是/光明网(辅助)": gnews_url("(半月谈 OR 求是 OR 光明日报 OR 学习强国) (时政 OR 评论) when:1d"),
    "国际视角辅助(涉华外交/经贸)": gnews_url("中国 (外交 OR 经贸 OR 国际合作) when:1d"),
}
EXAM_NOTICE_RE = re.compile(
    r"(公务员|事业单位|事业编|公开招聘|社会招聘|校园招聘|招聘公告|人才招聘|国企招聘|省属企业|市属国企|选聘|招录|选调生|笔试|面试|资格复审|拟聘用|拟录用|人事考试|体检|考察|三支一扶|校招|社招)"
)
USER_AGENT = "Mozilla/5.0 (compatible; GongkaoDailyDigest/1.0)"


def _recent_date_tokens(now):
    tokens = set()
    for delta in (0, 1):
        d = now - timedelta(days=delta)
        tokens.update(d.strftime(f) for f in ("%Y%m%d", "%Y/%m%d", "%Y/%m/%d", "%Y-%m-%d"))
        tokens.add(f"{d.year}/{d.month}/{d.day}")
    return tokens


def _date_tag_from_url(url, now):
    yest = now - timedelta(days=1)
    if any(yest.strftime(f) in url for f in ("%Y%m%d", "%Y/%m%d", "%Y/%m/%d", "%Y-%m-%d")):
        return yest.strftime("%m-%d")
    return now.strftime("%m-%d")


def _decode_cn_html(raw, markers):
    text = raw.decode("utf-8", errors="ignore")
    return text if any(m in text for m in markers) else raw.decode("gb18030", errors="ignore")


def _collect_rss(feeds, cutoff, seen, max_per_feed, max_items, prefix="", kw_re=None):
    items = []
    for name, url in feeds.items():
        if len(items) >= max_items:
            break
        try:
            feed = parse_feed_with_cn_fallback(url, user_agent=USER_AGENT)
            count = 0
            for e in feed.entries:
                if count >= max_per_feed or len(items) >= max_items:
                    break
                pub = e.get("published_parsed")
                if not pub:
                    continue
                dt = datetime.fromtimestamp(calendar.timegm(pub), tz=timezone.utc)
                if dt < cutoff:
                    continue
                title = clean_text(e.get("title", "无标题"), max_len=0)
                if kw_re and (len(title) < 8 or not kw_re.search(title)):
                    continue
                key = title[:22 if kw_re else 24]
                if key in seen:
                    continue
                seen.add(key)
                tag = f"{prefix}{name}|{dt.astimezone(BEIJING_TZ).strftime('%m-%d %H:%M')}"
                summary = "" if kw_re else clean_text(e.get("summary", ""), max_len=100)
                items.append(f"- [{tag}] {title} | {e.get('link', '')}" + (f" | {summary}" if summary else ""))
                count += 1
        except Exception as exc:
            print(f"抓取失败 {name}: {exc}")
    return items


def fetch_60s_daily():
    try:
        info = fetch_json("https://60s.viki.moe/v2/60s", ua=USER_AGENT).get("data", {})
        return [f"- [每日60秒要闻|{info.get('date', '今日')}] {x}" for x in info.get("news", [])[:15] if x]
    except Exception as e:
        print(f"抓取每日60秒失败: {e}")
        return []


def fetch_direct_official_pages(seen, max_per_site=15, max_total=80):
    now = get_beijing_now()
    valid_dates, results = _recent_date_tokens(now), []
    for name, base_url in DIRECT_NEWS_PAGES:
        if len(results) >= max_total:
            break
        try:
            page = _decode_cn_html(fetch_url_bytes(base_url, {"User-Agent": DEFAULT_UA}, 10, False, fallback_cn_proxy=True), ("江苏", "新华"))
            count = 0
            for href, raw_t in re.findall(r'<a[^>]+href="([^"]+)"[^>]*>([^<]{8,55})</a>', page):
                if count >= max_per_site or len(results) >= max_total:
                    break
                if not href.strip() or href.strip().startswith(("javascript:", "#")):
                    continue
                full_url = urllib.parse.urljoin(base_url, href.strip())
                if not any(d in full_url for d in valid_dates):
                    continue
                title = clean_text(raw_t, max_len=0)
                if len(title) < 8 or title[:20] in seen:
                    continue
                seen.add(title[:20])
                results.append(f"- [{name}|{_date_tag_from_url(full_url, now)}] {title} | {full_url}")
                count += 1
        except Exception as e:
            print(f"直采 {name} 失败: {e}")
    return results


def fetch_jiangsu_hrss_notices(seen, hours=48, max_per_site=5, max_total=60):
    now = get_beijing_now()
    valid_dates = _recent_date_tokens(now)
    proxy_url = os.environ.get("CN_PROXY_URL", "").strip()
    headers = {"User-Agent": DEFAULT_UA, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8", "Accept-Language": "zh-CN,zh;q=0.9", "Cache-Control": "no-cache"}
    results, ok_b, skip_b = [], [], []

    def _patrol(item):
        name, base_url = item
        try:
            raw = fetch_url_bytes(base_url, {**headers, "Referer": base_url}, 6, False, prefer_cn_proxy=bool(proxy_url), fallback_cn_proxy=True)
            page = _decode_cn_html(raw, ("人社", "人事", "国资", "政府", "招聘"))
            hits = []
            for a_tag, inner in re.findall(r"(<a\b[^>]+>)([^<]{4,100})</a>", page):
                if len(hits) >= max_per_site:
                    break
                hm = re.search(r'href="([^"]+)"', a_tag)
                if not hm or hm.group(1).strip().startswith(("javascript:", "#")):
                    continue
                full_url = urllib.parse.urljoin(base_url, hm.group(1).strip())
                if not any(d in full_url for d in valid_dates):
                    continue
                tm = re.search(r'title="([^"]{6,120})"', a_tag)
                title = clean_text(tm.group(1) if tm else inner, max_len=0)
                if len(title) >= 8 and EXAM_NOTICE_RE.search(title):
                    hits.append((title, f"- [官方招考巡检|{name}|{_date_tag_from_url(full_url, now)}] {title} | {full_url}"))
            return name, True, hits, None
        except Exception as exc:
            return name, False, [], exc

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
        for name, ok, hits, err in ex.map(_patrol, JIANGSU_HRSS_PAGES):
            if ok:
                ok_b.append(name)
                for title, line in hits:
                    if len(results) < max_total and title[:22] not in seen:
                        seen.add(title[:22])
                        results.append(line)
            else:
                skip_b.append(name)
                print(f"巡检 {name} 直连跳过（将走官网RSS兜底）: {err}")

    print(
        f"江苏人社/国资委/县级市官网巡检完成（模式：{'国内云服务器隧道' if proxy_url else 'GitHub直连'}）："
        f"共 {len(JIANGSU_HRSS_PAGES)} 个，直连成功 {len(ok_b)} 个，直连跳过 {len(skip_b)} 个"
        + (f"（跳过：{'、'.join(skip_b)}）" if skip_b else "（全部直通）")
    )
    results.extend(_collect_rss(
        JIANGSU_HRSS_RSS_FEEDS, datetime.now(timezone.utc) - timedelta(hours=hours),
        seen, max_per_feed=10, max_items=max(0, max_total - len(results)),
        prefix="官方招考巡检|", kw_re=EXAM_NOTICE_RE,
    ))
    return results


def fetch_recent_news(hours=24, max_per_feed=15, max_domestic_posts=120):
    cutoff, seen = datetime.now(timezone.utc) - timedelta(hours=hours), set()
    domestic_rss = _collect_rss(DOMESTIC_RSS_FEEDS, cutoff, seen, max_per_feed, max_domestic_posts)
    direct_pages = fetch_direct_official_pages(seen, 15, 80)
    hrss_notices = fetch_jiangsu_hrss_notices(seen, 48, 5, 60)
    daily_60s = fetch_60s_daily()
    weibo = [f"- [微博热搜#{i}] {x['title'].strip()} | {x.get('link') or x.get('url') or ''}" for i, x in enumerate(fetch_hot_board("微博热搜", "https://60s.viki.moe/v2/weibo", "https://uapis.cn/api/v1/misc/hotboard?type=weibo", 15, USER_AGENT), 1) if (x.get("title") or "").strip()]
    baidu = [f"- [百度热搜#{i}] {x['title'].strip()} | {x.get('link') or x.get('url') or ''}" for i, x in enumerate(fetch_hot_board("百度热搜", None, "https://uapis.cn/api/v1/misc/hotboard?type=baidu", 15, USER_AGENT), 1) if (x.get("title") or "").strip()]
    aux_rss = _collect_rss(AUXILIARY_RSS_FEEDS, cutoff, seen, 3, 6)

    print(f"共抓取全国官媒 RSS {len(domestic_rss)} 条，江苏及科技官媒直采 {len(direct_pages)} 条，人社及国资委招考巡检 {len(hrss_notices)} 条，每日60秒 {len(daily_60s)} 条，微博热搜 {len(weibo)} 条，百度热搜 {len(baidu)} 条，辅助源 {len(aux_rss)} 条")
    hrss_block = "\n".join(hrss_notices) if hrss_notices else "（本次巡检近48小时暂未发现新增公务员/事业编/国企招聘公告）"
    return "\n".join(domestic_rss + direct_pages + daily_60s + weibo + baidu + aux_rss) + "\n\n=== 中央人社、江苏人社及国资委招考招聘专项巡检结果 ===\n" + hrss_block


def summarize_with_ai(raw_news):
    if not raw_news.strip():
        return "过去 24 小时内暂无重点公考时政新动态。"
    prompt = f"""你是一位拥有 15 年命题研究经验的中国公务员考试（国考）与江苏省公务员考试（苏考）/江苏事业单位考试（公共基础知识）首席时政教研专家。当前北京时间是 {get_beijing_now().strftime('%Y-%m-%d %H:%M')}。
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
    return call_llm(prompt, temperature=0.3, thinking_max_tokens=32768, fallback_max_tokens=6000)


def send_email(content):
    now = get_beijing_now()
    date_s = now.strftime("%Y-%m-%d")
    send_html_email(
        subject=f"【公考时政日报】国考 & 江苏公考/事业编热点 ({date_s})",
        sender_name="公考时政助手", md_content=content, receivers_raw=os.environ["GONGKAO_EMAIL_RECEIVERS"],
        accent_color="#b91c1c", header_emoji="🏛️",
        subtitle=f"{date_s} · 北京时间 {now.strftime('%H:%M')} 推送 · 国考 / 苏考 / 江苏事业编时政精选",
        enable_poster=True, poster_badge="公考早报", poster_title="公考时政日报",
        poster_bg_gradient="linear-gradient(180deg, #fde8e8 0%, #fdf4f2 50%, #fffaf9 100%)",
    )
    save_daily_archive("gongkao", content, date_str=date_s)


if __name__ == "__main__":
    send_email(summarize_with_ai(fetch_recent_news(hours=24)))
