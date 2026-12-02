# -*- coding: utf-8 -*-
"""
六间房直播 — CatVod / TVBox 爬虫

接口来源（参考 liuchuancong/pure_live 的 sixroom_api.dart 复刻，AGPL-3.0）：
  目录  GET  https://v.6.cn/
        HTML 里 window.__SMARTY_ALL_VARIABLES__ 的 typeList 就是全部在播房间
        （364 个，带 rid / uid / username / pic / count / anchor_area / livetitle）
  取流  POST https://v.6.cn/coop/mobile/index.php?padapi=coop-mobile-inroom.php
        表单 ruid=<uid>  → content.liveinfo.flvtitle
  播放  https://wlive.6rooms.com/httpflv/<flvtitle>.flv
        302 跳到 CDN，返回 video/x-flv
  搜索  GET  https://v.6.cn/search.php?type=use&key=<关键词>

特点：
  · 全程不需要签名 / 登录
  · 目录一次请求就拿到全部房间，分类和排序在本地做
  · 播放只有 FLV 一种，直播流总时长为 0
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

SITE = "https://v.6.cn"
MEDIA = "https://wlive.6rooms.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
UA_M = ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1")
DEBUG = True
CACHE_TTL = 300
PAGE_SIZE = 20


def _dbg(*a):
    if DEBUG:
        try:
            print("[六间房]", *a)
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


class Spider(_Base):
    _CACHE = {}

    def getName(self):
        return "六间房直播"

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
    def _get(self, url, timeout=15, retry=1, headers=None):
        if self.s is None:
            return ""
        last = ""
        for i in range(retry + 1):
            try:
                r = self.s.get(url, timeout=timeout, verify=False, headers=headers)
                if r.status_code == 200:
                    r.encoding = 'utf-8'
                    return r.text or ""
                last = "http %s" % r.status_code
            except Exception as e:
                last = str(e)
            if i < retry:
                time.sleep(0.3)
        _dbg("get fail", last, url)
        return ""

    # ---------- 目录 ----------
    def _catalog(self):
        """一次拿全量房间，缓存 5 分钟"""
        now = time.time()
        hit = self._CACHE.get("catalog")
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]
        html = self._get(SITE + "/", timeout=20, retry=1)
        rooms = self._parse_catalog(html)
        if rooms:
            self._CACHE["catalog"] = (now, rooms)
        return rooms

    @staticmethod
    def _parse_catalog(html):
        if not html:
            return []
        i = html.find('window.__SMARTY_ALL_VARIABLES__')
        if i < 0:
            return []
        j = html.find('{', i)
        if j < 0:
            return []
        try:
            obj, _ = json.JSONDecoder().raw_decode(html[j:])
        except Exception:
            return []
        tl = obj.get("typeList")
        try:
            rows = json.loads(tl) if isinstance(tl, str) else (tl or [])
        except Exception:
            return []
        out, seen = [], set()
        for r in rows:
            rid = str(r.get("rid") or "").strip()
            uid = str(r.get("uid") or "").strip()
            if not rid or not uid or rid in seen:
                continue
            if not rid.isdigit() or not uid.isdigit():
                continue
            seen.add(rid)
            nick = _text(r.get("username")) or "六间房"
            title = _text(r.get("livetitle")) or _text(r.get("userMood")) or nick
            out.append({
                "rid": rid,
                "uid": uid,
                "nick": nick,
                "title": title,
                "pic": _text(r.get("pic")),
                "area": _text(r.get("anchor_area")) or "其他",
                "count": _num(r.get("count")),
            })
        return out

    def _areas(self):
        rooms = self._catalog()
        order = ["歌区", "舞区", "脱口秀", "星颜", "派对", "素人"]
        got = []
        for a in order:
            if any(x["area"] == a for x in rooms):
                got.append(a)
        for a in {x["area"] for x in rooms}:
            if a not in got:
                got.append(a)
        return got

    # ---------- 房间详情 ----------
    def _room_info(self, uid):
        """POST 移动端接口，拿 flvtitle / 标题 / 封面"""
        if self.s is None or not uid:
            return {}
        try:
            r = self.s.post(
                SITE + "/coop/mobile/index.php?padapi=coop-mobile-inroom.php",
                data={"av": "3.1", "encpass": "", "logiuid": "", "project": "v6iphone",
                      "rate": "1", "rid": "", "ruid": uid},
                timeout=15, verify=False,
                headers={"User-Agent": UA_M, "Referer": SITE + "/", "Origin": SITE},
            )
            if r.status_code != 200:
                return {}
            j = r.json()
        except Exception as e:
            _dbg("room err", e)
            return {}
        if str(j.get("flag")) != "001":
            return {}
        c = j.get("content") or {}
        ri = c.get("roominfo") or {}
        li = c.get("liveinfo") or {}
        pi = c.get("roomParamInfo") or {}
        flv = str(li.get("flvtitle") or "").strip()
        live_id = str(li.get("id") or "").strip()
        return {
            "nick": _text(ri.get("alias")),
            "title": _text(li.get("title")) or _text(ri.get("userMood")),
            "area": _text(ri.get("anchor_area")),
            "fans": _num(pi.get("fans_num")),
            "cover": _text(li.get("spredPic")) or _text(li.get("largepic")) or _text(li.get("pic")),
            "flvtitle": flv,
            "live": bool(flv and live_id),
            "private": str(c.get("isPriveRoom")).lower() in ("1", "true"),
        }

    # ---------- TVBox 接口 ----------
    def homeContent(self, filter):
        classes = [{"type_id": "all", "type_name": "全部直播"}]
        classes += [{"type_id": a, "type_name": a} for a in self._areas()]
        return {"class": classes, "filters": {}}

    def homeVideoContent(self):
        rooms = sorted(self._catalog(), key=lambda x: x["count"], reverse=True)
        return {"list": [self._card(r) for r in rooms[:20]]}

    @staticmethod
    def _card(r):
        remarks = ("%s 人气" % r["count"]) if r.get("count") else ""
        return {
            "vod_id": r["uid"],
            "vod_name": r["nick"],
            "vod_pic": r.get("pic", ""),
            "vod_remarks": remarks,
            "vod_content": r.get("title", ""),
        }

    def categoryContent(self, tid, pg, filter, extend):
        try:
            pg = int(pg or 1)
        except Exception:
            pg = 1
        rooms = self._catalog()
        if tid and tid != "all":
            rooms = [x for x in rooms if x["area"] == tid]
        # 固定按人气降序
        rooms = sorted(rooms, key=lambda x: x["count"], reverse=True)
        total = len(rooms)
        start = (pg - 1) * PAGE_SIZE
        page = rooms[start:start + PAGE_SIZE] if start < total else []
        pagecount = (total + PAGE_SIZE - 1) // PAGE_SIZE if total else 1
        return {"list": [self._card(r) for r in page], "page": pg,
                "pagecount": pagecount, "limit": PAGE_SIZE, "total": total}

    def detailContent(self, ids):
        uid = str(ids[0] if isinstance(ids, list) and ids else ids).strip()
        info = self._room_info(uid)
        # 目录里的缓存信息兜底
        cat = next((x for x in self._catalog() if x["uid"] == uid), {})
        nick = info.get("nick") or cat.get("nick") or ("六间房 " + uid)
        title = info.get("title") or cat.get("title") or nick
        cover = info.get("cover") or cat.get("pic") or ""
        area = info.get("area") or cat.get("area") or ""
        lines = []
        if uid:
            lines.append("FLV$" + uid)
        if not lines:
            lines.append("直播$" + uid)
        remarks = "直播中" if info.get("live") else "未开播"
        name = nick
        if title and title != nick and nick not in title:
            name = "%s · %s" % (nick, title)
        content = "房间号：%s\n主播：%s\n分类：%s" % (cat.get("rid", "-"), nick, area or "-")
        if info.get("fans"):
            content += "\n粉丝：%s" % info["fans"]
        if info.get("private"):
            content += "\n（私密房间，可能需要密码）"
        video = {
            "vod_id": uid,
            "vod_name": name,
            "vod_pic": cover,
            "vod_remarks": remarks,
            "vod_content": content,
            "vod_play_from": "六间房",
            "vod_play_url": "#".join(lines),
        }
        return {"list": [video]}

    def playerContent(self, flag, id, vipFlags):
        uid = str(id or "").strip()
        info = self._room_info(uid)
        flv = info.get("flvtitle", "")
        if not flv:
            return {"parse": 0, "playUrl": "", "url": "", "header": ""}
        url = MEDIA + "/httpflv/" + flv + ".flv"
        header = {"User-Agent": UA_M, "Referer": SITE + "/"}
        return {"parse": 0, "playUrl": "", "url": url, "header": json.dumps(header)}

    def searchContent(self, key, quick, pg="1"):
        kw = (key or "").strip()
        if not kw:
            return {"list": []}
        url = SITE + "/search.php?type=use&key=" + urllib.parse.quote(kw)
        html = self._get(url, timeout=15, retry=1)
        rooms = self._parse_search(html)
        return {"list": [self._card(r) for r in rooms[:60]]}

    @staticmethod
    def _parse_search(html):
        if not html:
            return []
        out, seen = [], set()
        # <li data-uid="..."> 块里取 roomId / 昵称 / 头像 / 是否在播
        for m in re.finditer(r'<li[^>]+data-uid="(\d+)"([\s\S]{0,1600}?)</li>', html):
            uid, seg = m.group(1), m.group(2)
            if uid in seen:
                continue
            hm = re.search(r'href="[^"]*?/(\d{3,12})"', seg)
            if not hm:
                continue
            rid = hm.group(1)
            if rid in seen:
                continue
            nick = ""
            nm = re.search(r'class="[^"]*alias[^"]*"[^>]*>([^<]{1,40})', seg)
            if nm:
                nick = _text(nm.group(1))
            pic = ""
            pm = re.search(r'<img[^>]+(?:data-src|src)="([^"]+)"', seg)
            if pm:
                pic = _text(pm.group(1))
            if not nick:
                continue
            seen.add(uid)
            seen.add(rid)
            out.append({"rid": rid, "uid": uid, "nick": nick, "title": nick,
                        "pic": pic, "area": "", "count": 0})
        return out

    def localProxy(self, param):
        return None

    def isVideoFormat(self, url):
        return bool(url and ('.flv' in url or '.m3u8' in url))

    def manualVideoCheck(self):
        return False
