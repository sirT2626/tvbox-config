# -*- coding: utf-8 -*-
"""
抖音直播 — CatVod / TVBox 爬虫

数据来源（都是 SSR 直出，不需要 a_bogus 签名）：
  分类页  https://live.douyin.com/categorynew/4_103
  详情页  https://live.douyin.com/<web_rid>
  页面里的房间对象结构：
      {"title":"...","cover":{"url_list":["..."]},"stream_url":{
          "flv_pull_url":{...},"hls_pull_url_map":{"FULL_HD1":"...m3u8",...}},
       ...,"web_rid":"123456"}
  所以列表页就能拿到 房间号 / 标题 / 封面 / m3u8，播放不必再请求。

说明：
  1. 分类页无分页（?offset= 会让 SSR 不吐数据），每个分类约 15~17 个房间。
  2. 抖音搜索接口要签名，这里只支持「输入房间号直达」：
     搜索框输入 5~20 位纯数字，按房间号返回；输入其它词返回空。
  3. 流地址带 expire 签名，列表页拿到的 hls 有时效；
     playerContent 会优先用缓存的，失败再重新抓详情页换新地址。
"""
import sys
import re
import json
import base64
import urllib.parse

sys.path.append('..')
try:
    from base.spider import Spider as _Base
except ImportError:
    class _Base:
        pass

try:
    import requests as rq
    rq.packages.urllib3.disable_warnings()
except Exception:
    rq = None

SITE = "https://live.douyin.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
DEBUG = True

# 分类 id 来自页面导航 /categorynew/<id>
CATS = [
    ("4_101", "聊天"),
    ("4_102", "音乐"),
    ("4_103", "游戏"),
    ("4_104", "二次元"),
    ("4_105", "舞蹈"),
    ("4_106", "文化"),
    ("4_107", "生活"),
    ("4_108", "运动"),
]
CAT_NAMES = dict(CATS)


def _dbg(*a):
    if DEBUG:
        try:
            print("[抖音]", *a)
        except Exception:
            pass


def _clean(s):
    if not s:
        return ""
    s = str(s)
    s = s.replace('\\u0026', '&').replace('u0026', '&')
    s = s.replace('&amp;', '&').replace('\\/', '/')
    return s.strip()


def _b64e(s):
    return base64.urlsafe_b64encode(str(s).encode('utf-8')).decode('ascii').rstrip('=')


def _b64d(s):
    s = str(s)
    s += '=' * (-len(s) % 4)
    try:
        return base64.urlsafe_b64decode(s.encode('ascii')).decode('utf-8')
    except Exception:
        return ""


def _pack(rid, title, cover, hls):
    obj = {"r": rid, "t": title, "c": cover, "h": hls}
    return _b64e(json.dumps(obj, ensure_ascii=False, separators=(',', ':')))


def _unpack(vid):
    try:
        return json.loads(_b64d(vid))
    except Exception:
        return {}


class Spider(_Base):
    def getName(self):
        return "抖音直播"

    def init(self, extend=""):
        self.extend = extend or ""
        self.s = None
        if rq:
            self.s = rq.Session()
            self.s.headers.update({
                "User-Agent": UA,
                "Referer": SITE + "/",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9",
            })
        _dbg("init ok")

    # ---------- 网络 ----------
    def _get(self, url, timeout=15):
        if self.s is None:
            return ""
        try:
            r = self.s.get(url, timeout=timeout, verify=False, allow_redirects=True)
            if r.status_code != 200:
                _dbg("http", r.status_code, url)
                return ""
            r.encoding = 'utf-8'
            return r.text or ""
        except Exception as e:
            _dbg("err", e, url)
            return ""

    # ---------- 解析 ----------
    @staticmethod
    def _norm(html):
        """把页面里多层转义的引号还原，方便统一正则"""
        if not html:
            return ""
        h = html.replace('\\\\"', '"').replace('\\"', '"')
        return h

    @classmethod
    def _rooms(cls, html):
        """从分类页/详情页提取房间：rid / title / cover / hls

        房间对象以 {"title":"..","cover":{"url_list":[".."]} 开头，
        中间隔着 stream_url 等一大堆字段（1 万~2 万字符）才到 web_rid，
        所以按「下一个房间起点」切段，而不是按固定窗口回溯。
        """
        h = cls._norm(html)
        out = []
        seen = set()
        starts = list(re.finditer(
            r'"title"\s*:\s*"([^"]{1,120})"\s*,\s*"cover"\s*:\s*\{\s*"url_list"\s*:\s*\[\s*"([^"]+)"',
            h))
        for i, m in enumerate(starts):
            title = m.group(1).strip()
            cover = _clean(m.group(2))
            if not title or title.startswith('http'):
                continue
            end = starts[i + 1].start() if i + 1 < len(starts) else min(len(h), m.start() + 30000)
            seg = h[m.start():end]
            rm = re.search(r'"web_rid"\s*:\s*"(\d{5,})"', seg)
            if not rm:
                continue
            rid = rm.group(1)
            if rid in seen:
                continue
            hls = ""
            hm = re.search(
                r'"hls_pull_url_map"\s*:\s*\{[^{}]*?"(?:FULL_HD1|HD1|SD2|SD1)"\s*:\s*"([^"]+?\.m3u8[^"]*)"',
                seg)
            if hm:
                hls = _clean(hm.group(1))
            if not hls:
                hm = re.search(r'"hls_pull_url"\s*:\s*"([^"]+?\.m3u8[^"]*)"', seg)
                if hm:
                    hls = _clean(hm.group(1))
            seen.add(rid)
            out.append({"rid": rid, "title": title, "cover": cover, "hls": hls})
        return out

    @classmethod
    def _detail(cls, html, rid):
        """详情页补充：主播名、在线人数、最新 hls"""
        h = cls._norm(html)
        nick = ""
        nm = re.search(r'"owner"\s*:\s*\{[^{}]*?"nickname"\s*:\s*"([^"]{1,60})"', h)
        if not nm:
            nm = re.search(r'"nickname"\s*:\s*"([^"]{1,60})"', h)
        if nm:
            nick = nm.group(1).strip()
        users = ""
        um = re.search(r'"user_count_str"\s*:\s*"([^"]{1,20})"', h)
        if um:
            users = um.group(1).strip()
        hls = ""
        for pat in (r'"hls_pull_url"\s*:\s*"([^"]+?\.m3u8[^"]*)"',
                    r'"hls_pull_url_map"\s*:\s*\{[^{}]*?"(?:FULL_HD1|HD1)"\s*:\s*"([^"]+?\.m3u8[^"]*)"'):
            hm = re.search(pat, h)
            if hm:
                hls = _clean(hm.group(1))
                break
        live = bool(re.search(r'"status"\s*:\s*2\b', h)) or bool(hls)
        return {"nick": nick, "users": users, "hls": hls, "live": live}

    # ---------- TVBox 接口 ----------
    def homeContent(self, filter):
        classes = [{"type_id": k, "type_name": v} for k, v in CATS]
        return {"class": classes, "filters": {}}

    def homeVideoContent(self):
        tid = "4_103"
        rooms = self._rooms(self._get(SITE + "/categorynew/" + tid))
        if not rooms:
            rooms = self._rooms(self._get(SITE + "/category/1"))
        return {"list": [self._card(r, tid) for r in rooms[:20]]}

    @staticmethod
    def _card(r, tid):
        title = r.get("title") or ("抖音房间 " + r.get("rid", ""))
        return {
            "vod_id": _pack(r.get("rid", ""), title, r.get("cover", ""), r.get("hls", "")),
            "vod_name": title,
            "vod_pic": r.get("cover", ""),
            "vod_remarks": "直播中" if r.get("hls") else "",
            "vod_content": "抖音直播间 " + r.get("rid", ""),
            "type_id": tid,
        }

    def categoryContent(self, tid, pg, filter, extend):
        pg = int(pg or 1)
        if pg > 1:
            # 分类页没有可用分页，第 2 页起直接返回空，避免壳无限翻页
            return {"list": [], "page": pg, "pagecount": 1, "limit": 0, "total": 0}
        url = SITE + "/categorynew/" + (tid if tid in CAT_NAMES else "4_103")
        rooms = self._rooms(self._get(url))
        if not rooms:
            rooms = self._rooms(self._get(SITE + "/category/1"))
        vod = [self._card(r, tid) for r in rooms]
        return {"list": vod, "page": 1, "pagecount": 1, "limit": len(vod), "total": len(vod)}

    def detailContent(self, ids):
        vid = ids[0] if isinstance(ids, list) and ids else str(ids)
        info = _unpack(vid)
        rid = info.get("r", "")
        title = info.get("t", "") or ("抖音房间 " + rid)
        cover = info.get("c", "")
        hls = info.get("h", "")
        nick, users = "", ""
        if rid:
            d = self._detail(self._get(SITE + "/" + rid), rid)
            if d.get("nick"):
                nick = d["nick"]
            if d.get("users"):
                users = d["users"]
            if d.get("hls"):
                hls = d["hls"]
        name = title
        if nick and nick not in title:
            name = "%s · %s" % (nick, title)
        remarks = "直播中"
        if users:
            remarks = "%s 人在看" % users
        video = {
            "vod_id": vid,
            "vod_name": name,
            "vod_pic": cover,
            "vod_remarks": remarks,
            "vod_content": "抖音直播间 %s\n主播：%s\n在线：%s" % (rid, nick or "-", users or "-"),
            "vod_play_from": "抖音直播",
            "vod_play_url": "直播$" + vid,
        }
        return {"list": [video]}

    def playerContent(self, flag, id, vipFlags):
        info = _unpack(id)
        rid = info.get("r", "")
        hls = info.get("h", "")
        # 列表页缓存的地址可能过期，重新抓一次详情页
        if rid:
            d = self._detail(self._get(SITE + "/" + rid), rid)
            if d.get("hls"):
                hls = d["hls"]
        if not hls:
            return {"parse": 0, "playUrl": "", "url": "", "header": ""}
        header = {
            "User-Agent": UA,
            "Referer": SITE + "/",
            "Origin": SITE,
        }
        return {"parse": 0, "playUrl": "", "url": hls, "header": json.dumps(header)}

    def searchContent(self, key, quick, pg="1"):
        k = (key or "").strip()
        if not re.fullmatch(r"\d{5,20}", k):
            # 抖音搜索接口需要签名，这里只支持房间号直达
            return {"list": [], "msg": "请输入抖音直播间房间号（纯数字）"}
        title = "抖音房间 " + k
        hls = ""
        cover = ""
        d = self._detail(self._get(SITE + "/" + k), k)
        if d.get("hls"):
            hls = d["hls"]
        if d.get("nick"):
            title = "%s · %s" % (d["nick"], k)
        r = {"rid": k, "title": title, "cover": cover, "hls": hls}
        return {"list": [self._card(r, "search")]}

    def localProxy(self, param):
        return None

    def isVideoFormat(self, url):
        return bool(url and ('.m3u8' in url or '.flv' in url))

    def manualVideoCheck(self):
        return False
