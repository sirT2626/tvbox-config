# -*- coding: utf-8 -*-
"""
YY 直播 — CatVod / TVBox 爬虫

接口链路（参考 liuchuancong/pure_live 的 yy_site.dart 复刻，AGPL-3.0）：
  分类列表  GET https://www.yy.com/c/yycom/category/getCategory.action?parentId=1
  分类参数  各分类页里的 pageInfo：moduleId / biz / subBiz（已实测后固化在 AREAS）
  房间列表  GET https://www.yy.com/more/page.action?page=N&pageSize=30&moduleId=..&biz=..&subBiz=..
            → data.data[]：sid(房间号) / uid / name(主播) / desc(标题) / thumb(封面) / users(人气)
  播放      POST https://stream-manager.yy.com/v3/channel/streams?uid=0&cid=<sid>&sid=<sid>&appid=0&sequence=<ms>&encode=json
            body 是 JSON（head/client_attribute/avp_parameter），Content-Type: text/plain
            → avp_info_res.stream_line_addr[*].cdn_info.url（FLV）

特点：
  · 不需要登录 / 签名，只要正确的时间戳和 text/plain 请求体
  · 列表是真分页（page 参数直接透传），每页 30
  · 播放只有 FLV
"""
import sys
import re
import json
import time
import html as htmllib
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

SITE = "https://www.yy.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
DEBUG = True
PAGE_SIZE = 20
LIST_SIZE = 30
CACHE_TTL = 180

# 分类参数实测值（moduleId, biz, subBiz）
# YY 顶层有三组：parentId=1 娱乐 / 2 游戏 / 3 其他，这里合并常用的
AREAS = [
    ("音乐", "308", "sing", "idx"),
    ("脱口秀", "328", "talk", "idx"),
    ("舞蹈", "313", "dance", "idx"),
    ("颜值", "449237", "pretty", "idx"),
    ("户外", "1872", "red", "idx"),
    ("喊麦", "322", "mc", "idx"),
    ("王者荣耀", "1180", "game", "idx"),
    ("猜你喜欢", "1924", "other", "nice"),
]
AREA_MAP = {a[0]: a for a in AREAS}


def _dbg(*a):
    if DEBUG:
        try:
            print("[YY]", *a)
        except Exception:
            pass


def _text(v):
    if v is None:
        return ""
    s = htmllib.unescape(str(v))
    s = re.sub(r'<[^>]+>', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()


def _num(v):
    try:
        return int(float(str(v).strip()))
    except Exception:
        return 0


def _fix_url(u):
    u = _text(u)
    if u.startswith('//'):
        return 'https:' + u
    return u


class Spider(_Base):
    _CACHE = {}

    def getName(self):
        return "YY直播"

    def init(self, extend=""):
        self.extend = extend or ""
        self.s = None
        if rq:
            self.s = rq.Session()
            self.s.headers.update({
                "User-Agent": UA,
                "Referer": SITE + "/",
                "Accept-Language": "zh-CN,zh;q=0.9",
            })
        _dbg("init ok")

    # ---------- 网络 ----------
    def _get_json(self, url, params=None, timeout=15, headers=None):
        if self.s is None:
            return {}
        try:
            r = self.s.get(url, params=params, timeout=timeout, verify=False, headers=headers)
            if r.status_code != 200:
                return {}
            return r.json()
        except Exception as e:
            _dbg("get err", e, url)
            return {}

    # ---------- 房间列表 ----------
    def _list_page(self, area, pg):
        """按分类取一页房间（真分页）"""
        name, mid, biz, sub = area
        key = "list:%s:%d" % (name, pg)
        now = time.time()
        hit = self._CACHE.get(key)
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]
        j = self._get_json(SITE + "/more/page.action", params={
            "page": str(pg), "pageSize": str(LIST_SIZE),
            "moduleId": mid, "biz": biz, "subBiz": sub,
        }, headers={"Referer": SITE + "/"})
        d = (j.get("data") or {})
        rows = d.get("data") or []
        total = _num(d.get("totalCount"))
        rooms = [self._row(x, name) for x in rows if isinstance(x, dict)]
        rooms = [r for r in rooms if r["sid"]]
        out = (rooms, total)
        if rooms:
            self._CACHE[key] = (now, out)
        return out

    @staticmethod
    def _row(x, area=""):
        return {
            "sid": str(x.get("sid") or "").strip(),
            "uid": str(x.get("uid") or "").strip(),
            "name": _text(x.get("name")) or "YY主播",
            "desc": _text(x.get("desc")) or _text(x.get("name")),
            "thumb": _fix_url(x.get("thumb")) or _fix_url(x.get("avatar")),
            "area": area,
            "users": _num(x.get("users")),
        }

    def _all_first_pages(self):
        """「全部」= 各分类第一页聚合，按人气排序"""
        now = time.time()
        hit = self._CACHE.get("__all__")
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]
        merged, seen = [], set()
        for area in AREAS:
            rooms, _ = self._list_page(area, 1)
            for r in rooms:
                if r["sid"] in seen:
                    continue
                seen.add(r["sid"])
                merged.append(r)
        merged.sort(key=lambda x: x["users"], reverse=True)
        if merged:
            self._CACHE["__all__"] = (now, merged)
        return merged

    # ---------- 播放 ----------
    def _stream_url(self, sid):
        if self.s is None or not sid:
            return ""
        seq = int(time.time() * 1000)
        body = {
            "head": {"seq": seq, "appidstr": "0", "bidstr": "121", "cidstr": sid,
                     "sidstr": sid, "uid64": 0, "client_type": 108, "client_ver": "1.0",
                     "stream_sys_ver": 1, "app": "yylive_web", "playersdk_ver": "1.0",
                     "thundersdk_ver": "0", "streamsdk_ver": "1.0"},
            "client_attribute": {"client": "web", "model": "web0", "cpu": "",
                                 "graphics_card": "", "os": "chrome", "osversion": "128.0.0.0",
                                 "vsdk_version": "", "app_identify": "", "app_version": "",
                                 "business": "", "width": "1366", "height": "768", "scale": "",
                                 "client_type": 8, "h265": 0},
            "avp_parameter": {"version": 1, "client_type": 8, "service_type": 0, "imsi": 0,
                              "send_time": seq // 1000, "line_seq": -1, "gear": 1200,
                              "ssl": 1, "stream_format": 0},
        }
        try:
            r = self.s.post(
                "https://stream-manager.yy.com/v3/channel/streams",
                params={"uid": "0", "cid": sid, "sid": sid, "appid": "0",
                        "sequence": str(seq), "encode": "json"},
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "text/plain;charset=UTF-8",
                         "Referer": "%s/%s/%s" % (SITE, sid, sid)},
                timeout=15, verify=False,
            )
            if r.status_code != 200:
                _dbg("stream http", r.status_code, sid)
                return ""
            j = r.json()
        except Exception as e:
            _dbg("stream err", e, sid)
            return ""
        avp = j.get("avp_info_res") or {}
        lines = avp.get("stream_line_addr") or {}
        # 优先取 FLV，其次任意 http(s) 地址
        best = ""
        for v in lines.values():
            u = _fix_url(((v or {}).get("cdn_info") or {}).get("url"))
            if not u:
                continue
            if ".flv" in u:
                return u
            if not best:
                best = u
        return best

    # ---------- TVBox 接口 ----------
    def homeContent(self, filter):
        classes = [{"type_id": "all", "type_name": "全部直播"}]
        classes += [{"type_id": a[0], "type_name": a[0]} for a in AREAS]
        return {"class": classes, "filters": {}}

    def homeVideoContent(self):
        rooms = self._all_first_pages()
        return {"list": [self._card(r) for r in rooms[:20]]}

    @staticmethod
    def _card(r):
        remarks = ""
        if r.get("users"):
            remarks = "%s 人气" % r["users"]
        elif r.get("area"):
            remarks = r["area"]
        return {
            "vod_id": r["sid"],
            "vod_name": r["name"],
            "vod_pic": r.get("thumb", ""),
            "vod_remarks": remarks,
            "vod_content": r.get("desc", ""),
        }

    def categoryContent(self, tid, pg, filter, extend):
        try:
            pg = int(pg or 1)
        except Exception:
            pg = 1
        if tid and tid in AREA_MAP:
            rooms, total = self._list_page(AREA_MAP[tid], pg)
            vod = [self._card(r) for r in rooms]
            pagecount = (total + LIST_SIZE - 1) // LIST_SIZE if total else pg
            return {"list": vod, "page": pg, "pagecount": pagecount,
                    "limit": LIST_SIZE, "total": total}
        # 全部：聚合首屏，本地分页
        rooms = self._all_first_pages()
        total = len(rooms)
        start = (pg - 1) * PAGE_SIZE
        page = rooms[start:start + PAGE_SIZE] if start < total else []
        pagecount = (total + PAGE_SIZE - 1) // PAGE_SIZE if total else 1
        return {"list": [self._card(r) for r in page], "page": pg,
                "pagecount": pagecount, "limit": PAGE_SIZE, "total": total}

    def _find_room(self, sid):
        for area in AREAS:
            rooms, _ = self._list_page(area, 1)
            for r in rooms:
                if r["sid"] == sid:
                    return r
        for r in self._all_first_pages():
            if r["sid"] == sid:
                return r
        return {}

    def detailContent(self, ids):
        sid = str(ids[0] if isinstance(ids, list) and ids else ids).strip()
        r = self._find_room(sid) or {"sid": sid, "name": "YY " + sid, "desc": "", "thumb": "", "users": 0}
        content = "房间号：%s\n主播：%s" % (sid, r.get("name", "-"))
        if r.get("users"):
            content += "\n人气：%s" % r["users"]
        video = {
            "vod_id": sid,
            "vod_name": r.get("name", "") or ("YY " + sid),
            "vod_pic": r.get("thumb", ""),
            "vod_remarks": ("%s 人气" % r["users"]) if r.get("users") else "直播中",
            "vod_content": content,
            "vod_play_from": "YY直播",
            "vod_play_url": "FLV$" + sid,
        }
        return {"list": [video]}

    def playerContent(self, flag, id, vipFlags):
        sid = str(id or "").strip()
        url = self._stream_url(sid)
        if not url:
            return {"parse": 0, "playUrl": "", "url": "", "header": ""}
        header = {"User-Agent": UA, "Referer": SITE + "/"}
        return {"parse": 0, "playUrl": "", "url": url, "header": json.dumps(header)}

    def searchContent(self, key, quick, pg="1"):
        kw = (key or "").strip()
        if not kw:
            return {"list": []}
        # 纯数字按房间号直达
        if re.fullmatch(r"\d{3,15}", kw):
            r = self._find_room(kw)
            if r:
                return {"list": [self._card(r)]}
            return {"list": [self._card({"sid": kw, "name": "YY " + kw, "desc": "", "thumb": "", "users": 0})]}
        # 关键词：在已加载的首屏里过滤
        low = kw.lower()
        hit = [r for r in self._all_first_pages()
               if low in r["name"].lower() or low in r["desc"].lower()]
        return {"list": [self._card(r) for r in hit[:60]]}

    def localProxy(self, param):
        return None

    def isVideoFormat(self, url):
        return bool(url and ('.flv' in url or '.m3u8' in url))

    def manualVideoCheck(self):
        return False
