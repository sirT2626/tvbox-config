# -*- coding: utf-8 -*-
"""
抖音直播 — CatVod / TVBox 爬虫

为什么不用官方列表接口：
    live.douyin.com/webcast/web/partition/detail/room/ 需要 a_bogus 签名，
    带 cookie 也返回 444（X-TT-System-Error: 3），纯 Python 没法稳定生成。
    所以走 SSR 页面直出：
      分类页  https://live.douyin.com/categorynew/4_103
      详情页  https://live.douyin.com/<web_rid>
    页面里房间对象结构：
      {"title":"...","cover":{"url_list":["..."]},"stream_url":{
          "flv_pull_url":{...},"hls_pull_url_map":{"FULL_HD1":"...m3u8",...}},
       ...,"web_rid":"123456","user_count_str":"2296"}

能力：
    · 分类：全部（8 类聚合去重）+ 聊天/音乐/游戏/二次元/舞蹈/文化/生活/运动
    · 列表：本地分页（每页 20），解决分类页不能 offset 的问题
    · 排序：默认 / 人气（解析「2万+」这类文案）
    · 详情：补主播名、在线人数、HLS + FLV 双线路
    · 搜索：纯数字按房间号直达；其它词在当前聚合列表里按标题/主播名过滤
    · 缓存：列表 5 分钟内复用，避免重复抓 1.5MB 页面
"""
import sys
import re
import json
import time
import base64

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
# 游戏分类下的二级分类（其它一级分类页面没有子分类入口）
GAME_SUBS = [
    ("4_103_1_1010045", "王者荣耀"),
    ("4_103_1_1010014", "英雄联盟"),
    ("4_103_1_1010032", "和平精英"),
    ("4_103_1_1010026", "绝地求生"),
    ("4_103_1_1010017", "无畏契约"),
    ("4_103_1_1011032", "三角洲行动"),
    ("4_103_1_1010042", "火影忍者手游"),
    ("4_103_1_1010146", "QQ飞车端游"),
]
PAGE_SIZE = 20
CACHE_TTL = 300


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


def _num(s):
    """把「2296」「2万+」「1.2w」解析成整数，用于人气排序"""
    if not s:
        return 0
    s = str(s).strip().replace('+', '').replace(',', '')
    try:
        if '亿' in s:
            return int(float(s.replace('亿', '')) * 100000000)
        if '万' in s:
            return int(float(s.replace('万', '')) * 10000)
        if 'w' in s.lower():
            return int(float(s.lower().replace('w', '')) * 10000)
        return int(float(s))
    except Exception:
        return 0


def _b64e(s):
    return base64.urlsafe_b64encode(str(s).encode('utf-8')).decode('ascii').rstrip('=')


def _b64d(s):
    s = str(s)
    s += '=' * (-len(s) % 4)
    try:
        return base64.urlsafe_b64decode(s.encode('ascii')).decode('utf-8')
    except Exception:
        return ""


def _pack(rid, title, cover, hls, flv=""):
    obj = {"r": rid, "t": title, "c": cover, "h": hls, "f": flv}
    return _b64e(json.dumps(obj, ensure_ascii=False, separators=(',', ':')))


def _unpack(vid):
    try:
        return json.loads(_b64d(vid))
    except Exception:
        return {}


class Spider(_Base):
    _CACHE = {}
    _PAGE_SEEN = {}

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
    def _get(self, url, timeout=15, retry=1):
        if self.s is None:
            return ""
        last = ""
        for i in range(retry + 1):
            try:
                r = self.s.get(url, timeout=timeout, verify=False, allow_redirects=True)
                if r.status_code == 200:
                    r.encoding = 'utf-8'
                    return r.text or ""
                last = "http %s" % r.status_code
            except Exception as e:
                last = str(e)
            if i < retry:
                time.sleep(0.4)
        _dbg("get fail", last, url)
        return ""

    # ---------- 解析 ----------
    @staticmethod
    def _norm(html):
        """还原页面里多层转义的引号，统一成正则好处理的形式"""
        if not html:
            return ""
        return html.replace('\\\\"', '"').replace('\\"', '"')

    @classmethod
    def _rooms(cls, html):
        """从分类页/详情页提取房间

        房间对象以 {"title":"..","cover":{"url_list":[".."]} 开头，
        中间隔着 stream_url 等字段（1~2 万字符）才到 web_rid，
        所以按「下一个房间起点」切段，避免跨对象误配。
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
            hls, flv = "", ""
            hm = re.search(
                r'"hls_pull_url_map"\s*:\s*\{[^{}]*?"(?:FULL_HD1|HD1|SD2|SD1)"\s*:\s*"([^"]+?\.m3u8[^"]*)"',
                seg)
            if hm:
                hls = _clean(hm.group(1))
            if not hls:
                hm = re.search(r'"hls_pull_url"\s*:\s*"([^"]+?\.m3u8[^"]*)"', seg)
                if hm:
                    hls = _clean(hm.group(1))
            fm = re.search(
                r'"flv_pull_url"\s*:\s*\{[^{}]*?"(?:FULL_HD1|HD1|SD1|SD2)"\s*:\s*"([^"]+?\.flv[^"]*)"',
                seg)
            if fm:
                flv = _clean(fm.group(1))
            us = re.search(r'"user_count_str"\s*:\s*"([^"]{1,20})"', seg)
            users = us.group(1).strip() if us else ""
            seen.add(rid)
            out.append({"rid": rid, "title": title, "cover": cover,
                        "hls": hls, "flv": flv, "users": users})
        return out

    @classmethod
    def _detail(cls, html):
        """详情页补充：主播名、在线人数、HLS/FLV 最新地址"""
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
        hls, flv = "", ""
        for pat in (r'"hls_pull_url"\s*:\s*"([^"]+?\.m3u8[^"]*)"',
                    r'"hls_pull_url_map"\s*:\s*\{[^{}]*?"(?:FULL_HD1|HD1)"\s*:\s*"([^"]+?\.m3u8[^"]*)"'):
            hm = re.search(pat, h)
            if hm:
                hls = _clean(hm.group(1))
                break
        fm = re.search(r'"flv_pull_url"\s*:\s*\{[^{}]*?"(?:FULL_HD1|HD1)"\s*:\s*"([^"]+?\.flv[^"]*)"', h)
        if fm:
            flv = _clean(fm.group(1))
        return {"nick": nick, "users": users, "hls": hls, "flv": flv, "live": bool(hls or flv)}

    # ---------- 聚合与缓存 ----------
    def _fetch_cat(self, tid, offset=0):
        key = tid if not offset else "%s@%d" % (tid, offset)
        now = time.time()
        hit = self._CACHE.get(key)
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]
        url = SITE + "/categorynew/" + tid
        if offset:
            url += "?offset=%d" % offset
        rooms = self._rooms(self._get(url, retry=1))
        if not rooms and not offset:
            # 分类页偶发空数据时退回通用分类
            rooms = self._rooms(self._get(SITE + "/category/1", retry=1))
        if rooms:
            self._CACHE[key] = (now, rooms)
        return rooms

    def _fetch_cat_bare(self, tid):
        """独立请求（线程安全），供「全部」并发聚合用"""
        now = time.time()
        hit = self._CACHE.get(tid)
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]
        if rq is None:
            return []
        url = SITE + "/categorynew/" + tid
        try:
            r = rq.get(url, headers={
                "User-Agent": UA,
                "Referer": SITE + "/",
                "Accept-Language": "zh-CN,zh;q=0.9",
            }, timeout=15, verify=False)
            rooms = self._rooms(r.text) if r.status_code == 200 else []
        except Exception:
            rooms = []
        if rooms:
            self._CACHE[tid] = (now, rooms)
        return rooms

    def _all_rooms(self):
        now = time.time()
        hit = self._CACHE.get("__all__")
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]
        tids = [c[0] for c in CATS] + [s[0] for s in GAME_SUBS]
        lists = []
        # 16 个页面串行要 14s，并行压到 3~5s；每个线程独立请求，避免共用 Session
        try:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=5) as ex:
                lists = list(ex.map(self._fetch_cat_bare, tids))
        except Exception as e:
            _dbg("parallel fail", e)
            lists = [self._fetch_cat_bare(t) for t in tids]
        merged, seen = [], set()
        for rooms in lists:
            for r in rooms:
                if r["rid"] in seen:
                    continue
                seen.add(r["rid"])
                merged.append(r)
        if merged:
            self._CACHE["__all__"] = (now, merged)
        return merged

    @staticmethod
    def _sorted(rooms, sort):
        if sort == "hot":
            return sorted(rooms, key=lambda x: _num(x.get("users")), reverse=True)
        return rooms

    # ---------- TVBox 接口 ----------
    def homeContent(self, filter):
        classes = [{"type_id": "all", "type_name": "全部直播"}]
        classes += [{"type_id": k, "type_name": v} for k, v in CATS]
        filters = {
            "all": [{
                "key": "sort",
                "name": "排序",
                "value": [
                    {"n": "默认", "v": "default"},
                    {"n": "人气", "v": "hot"},
                ],
            }],
            "4_103": [{
                "key": "sub",
                "name": "游戏分类",
                "value": [{"n": "全部", "v": ""}] + [{"n": n, "v": i} for i, n in GAME_SUBS],
            }],
        }
        return {"class": classes, "filters": filters}

    def homeVideoContent(self):
        # 首页只取一个分类，避免首屏等 8 个分类聚合（约 8s）
        rooms = self._sorted(self._fetch_cat("4_103"), "hot")
        if not rooms:
            rooms = self._sorted(self._all_rooms(), "hot")
        return {"list": [self._card(r, "all") for r in rooms[:20]]}

    @staticmethod
    def _card(r, tid=""):
        title = r.get("title") or ("抖音房间 " + r.get("rid", ""))
        users = r.get("users", "")
        remarks = ("%s 人在看" % users) if users else ("直播中" if r.get("hls") else "")
        return {
            "vod_id": _pack(r.get("rid", ""), title, r.get("cover", ""),
                            r.get("hls", ""), r.get("flv", "")),
            "vod_name": title,
            "vod_pic": r.get("cover", ""),
            "vod_remarks": remarks,
            "vod_content": "抖音直播间 " + r.get("rid", ""),
            "type_id": tid,
        }

    def categoryContent(self, tid, pg, filter, extend):
        try:
            pg = int(pg or 1)
        except Exception:
            pg = 1
        sort = ""
        sub = ""
        if isinstance(extend, dict):
            sort = extend.get("sort", "")
            sub = extend.get("sub", "")
        if tid == "all":
            # 「全部」= 各分类首屏聚合，总量固定，本地分页
            rooms = self._all_rooms()
            total = len(rooms)
            start = (pg - 1) * PAGE_SIZE
            page = rooms[start:start + PAGE_SIZE] if start < total else []
            pagecount = (total + PAGE_SIZE - 1) // PAGE_SIZE if total else 1
            return {"list": [self._card(r, tid) for r in page], "page": pg,
                    "pagecount": pagecount, "limit": PAGE_SIZE, "total": total}

        real_tid = sub if (tid == "4_103" and sub) else (tid if tid in CAT_NAMES else "4_103")
        # 单分类走官网 offset 真分页：offset=0/15/30...，每页约 15 个
        offset = (pg - 1) * 15
        # offset 翻页相邻页会重叠 2~3 个，这里做跨页去重，避免「翻页内容一样」
        if pg <= 1:
            self._PAGE_SEEN[real_tid] = set()
        seen = self._PAGE_SEEN.setdefault(real_tid, set())
        rooms = self._fetch_cat(real_tid, offset)
        fresh, got = [], set()
        for r in rooms:
            if r["rid"] not in seen and r["rid"] not in got:
                got.add(r["rid"])
                fresh.append(r)
        # 本页去重后太少就顺手补下一页，保证每页有货
        extra = offset + 15
        tries = 0
        while len(fresh) < 10 and tries < 2:
            for r in self._fetch_cat(real_tid, extra):
                if r["rid"] not in seen and r["rid"] not in got:
                    got.add(r["rid"])
                    fresh.append(r)
            extra += 15
            tries += 1
        seen.update(got)
        rooms = self._sorted(fresh, sort)
        vod = [self._card(r, tid) for r in rooms]
        # 本页还有货就允许多翻一页，翻到空页即停
        pagecount = pg + 1 if len(rooms) >= 10 else pg
        return {"list": vod, "page": pg, "pagecount": pagecount,
                "limit": len(vod), "total": 0}

    def detailContent(self, ids):
        vid = ids[0] if isinstance(ids, list) and ids else str(ids)
        info = _unpack(vid)
        rid = info.get("r", "")
        title = info.get("t", "") or ("抖音房间 " + rid)
        cover = info.get("c", "")
        hls = info.get("h", "")
        flv = info.get("f", "")
        nick, users = "", ""
        if rid:
            d = self._detail(self._get(SITE + "/" + rid, retry=1))
            if d.get("nick"):
                nick = d["nick"]
            if d.get("users"):
                users = d["users"]
            if d.get("hls"):
                hls = d["hls"]
            if d.get("flv"):
                flv = d["flv"]
        name = title
        if nick and nick not in title:
            name = "%s · %s" % (nick, title)
        remarks = "直播中"
        if users:
            remarks = "%s 人在看" % users
        lines = []
        # FLV 放第一条：直播流没有总时长，播放器显示 0；
        # HLS 是 master playlist（只有 STREAM-INF 没有分片），部分播放器会当成点播一直累加时长
        if flv:
            lines.append("FLV$" + _pack(rid, title, cover, hls, flv))
        if hls:
            lines.append("HLS$" + _pack(rid, title, cover, hls, flv))
        if not lines:
            lines.append("直播$" + vid)
        video = {
            "vod_id": vid,
            "vod_name": name,
            "vod_pic": cover,
            "vod_remarks": remarks,
            "vod_content": "抖音直播间 %s\n主播：%s\n在线：%s" % (rid, nick or "-", users or "-"),
            "vod_play_from": "抖音直播",
            "vod_play_url": "#".join(lines),
        }
        return {"list": [video]}

    def playerContent(self, flag, id, vipFlags):
        info = _unpack(id)
        rid = info.get("r", "")
        hls = info.get("h", "")
        flv = info.get("f", "")
        # 列表页缓存的地址可能过期，播放前重新抓详情页换新签名
        if rid:
            d = self._detail(self._get(SITE + "/" + rid, retry=1))
            if d.get("hls"):
                hls = d["hls"]
            if d.get("flv"):
                flv = d["flv"]
        flag_up = str(flag).upper()
        if flag_up == "HLS":
            url = hls or flv
        else:
            # 默认 FLV：纯直播流，播放器总时长为 0，不会像 HLS master 那样越播越长
            url = flv or hls
        if not url:
            return {"parse": 0, "playUrl": "", "url": "", "header": ""}
        header = {"User-Agent": UA, "Referer": SITE + "/", "Origin": SITE}
        return {"parse": 0, "playUrl": "", "url": url, "header": json.dumps(header)}

    def searchContent(self, key, quick, pg="1"):
        k = (key or "").strip()
        # 1) 纯数字：按房间号直达
        if re.fullmatch(r"\d{5,20}", k):
            d = self._detail(self._get(SITE + "/" + k, retry=1))
            title = ("%s · %s" % (d["nick"], k)) if d.get("nick") else ("抖音房间 " + k)
            r = {"rid": k, "title": title, "cover": "", "hls": d.get("hls", ""),
                 "flv": d.get("flv", ""), "users": d.get("users", "")}
            return {"list": [self._card(r, "search")]}
        # 2) 其它词：在聚合列表里按标题/主播名本地过滤
        kw = k.lower()
        hit = [r for r in self._all_rooms()
               if kw in (r.get("title") or "").lower()
               or kw in (r.get("users") or "").lower()
               or kw in (r.get("rid") or "")]
        return {"list": [self._card(r, "search") for r in hit[:60]]}

    def localProxy(self, param):
        return None

    def isVideoFormat(self, url):
        return bool(url and ('.m3u8' in url or '.flv' in url))

    def manualVideoCheck(self):
        return False
