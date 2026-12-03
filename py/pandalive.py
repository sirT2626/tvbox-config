# -*- coding: utf-8 -*-
"""
PandaTV（PandaLive 韩国站）— CatVod / TVBox 爬虫

接口（官方，无需签名）：
  列表  GET  https://api.pandalive.co.kr/v1/live?offset=0&limit=20
        → list[]：userId / userNick / title / category / isAdult / type / user / thumbUrl
          page: {offset, limit, total, page, lastPage}
  播放  POST https://api.pandalive.co.kr/v1/live/play
        form: action=watch & userId=<userId> & password=& shareLinkType=
        → PlayList.hls[0].url（AWS IVS 的 m3u8，带 JWT token）

两个关键点：
  1. IVS 的 token 里 `aws:strict-origin-enforcement = true`，
     拉流必须带 `Origin: https://www.pandalive.co.kr` + `Referer`，否则 403。
  2. token 约 10 分钟过期，所以播放前要重新调 play 接口拿新地址。
  3. 成人房（isAdult）需要登录 Cookie，这里只做普通房。
"""
import sys
import re
import json
import time
import html as htmllib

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

SITE = "https://www.pandalive.co.kr"
API = "https://api.pandalive.co.kr"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
DEBUG = True
PAGE_SIZE = 20

CAT_CN = {
    "ind": "综合",
    "music": "音乐",
    "talk": "聊天",
    "etc": "其他",
    "game": "游戏",
    "dance": "舞蹈",
}
CAT_ORDER = ["综合", "音乐", "聊天", "游戏", "舞蹈", "其他"]


def _dbg(*a):
    if DEBUG:
        try:
            print("[PandaTV]", *a)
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
    def getName(self):
        return "PandaTV"

    def init(self, extend=""):
        self.extend = extend or ""
        self.s = None
        if rq:
            self.s = rq.Session()
            self.s.headers.update({
                "User-Agent": UA,
                "Origin": SITE,
                "Referer": SITE + "/",
                "Accept-Language": "ko,zh-CN;q=0.8,en;q=0.6",
            })
        _dbg("init ok")

    # ---------- 网络 ----------
    def _get_json(self, url, params=None, timeout=15):
        if self.s is None:
            return {}
        try:
            r = self.s.get(url, params=params, timeout=timeout, verify=False)
            if r.status_code != 200:
                return {}
            return r.json()
        except Exception as e:
            _dbg("get err", e, url)
            return {}

    # ---------- 列表 ----------
    def _list(self, pg):
        off = (pg - 1) * PAGE_SIZE
        j = self._get_json(API + "/v1/live", params={"offset": str(off), "limit": str(PAGE_SIZE)})
        rows = j.get("list") or []
        page = j.get("page") or {}
        rooms = [self._row(x) for x in rows if isinstance(x, dict)]
        rooms = [r for r in rooms if r["uid"]]
        total = _num(page.get("total"))
        last = _num(page.get("lastPage"))
        return rooms, total, last

    @staticmethod
    def _row(x):
        cat = _text(x.get("category"))
        return {
            "uid": _text(x.get("userId")),
            "nick": _text(x.get("userNick")) or "PandaTV",
            "title": _text(x.get("title")),
            "cat": CAT_CN.get(cat, cat) or "其他",
            "adult": bool(x.get("isAdult")),
            "type": _text(x.get("type")),
            "users": _num(x.get("user")),
            "pic": _text(x.get("thumbUrl")) or _text(x.get("ivsThumbnail")),
            "fans": _num(x.get("fanCnt")),
        }

    # ---------- 播放 ----------
    def _play_url(self, uid):
        if self.s is None or not uid:
            return ""
        try:
            r = self.s.post(API + "/v1/live/play",
                            data={"action": "watch", "userId": uid,
                                  "password": "", "shareLinkType": ""},
                            timeout=15, verify=False)
            j = r.json()
        except Exception as e:
            _dbg("play err", e, uid)
            return ""
        err = j.get("errorData") or {}
        if err:
            _dbg("play denied", uid, err.get("code"))
            return ""
        pl = j.get("PlayList") or {}
        # hls 是自动档，hls2/hls3 是备用线路
        for k in ("hls", "hls2", "hls3"):
            arr = pl.get(k) or []
            if arr and arr[0].get("url"):
                return _text(arr[0]["url"])
        return ""

    # ---------- TVBox 接口 ----------
    def homeContent(self, filter):
        return {"class": [{"type_id": "all", "type_name": "全部直播"}],
                "filters": {}}

    def homeVideoContent(self):
        rooms, _, _ = self._list(1)
        rooms.sort(key=lambda x: x["users"], reverse=True)
        return {"list": [self._card(r) for r in rooms[:20]]}

    @staticmethod
    def _card(r):
        tags = []
        if r.get("users"):
            tags.append("%s 人" % r["users"])
        if r.get("adult"):
            tags.append("19+")
        return {
            "vod_id": r["uid"],
            "vod_name": r["nick"],
            "vod_pic": r.get("pic", ""),
            "vod_remarks": " ".join(tags) or r.get("cat", ""),
            "vod_content": r.get("title", ""),
        }

    def categoryContent(self, tid, pg, filter, extend):
        try:
            pg = int(pg or 1)
        except Exception:
            pg = 1
        rooms, total, last = self._list(pg)
        rooms.sort(key=lambda x: x["users"], reverse=True)
        pagecount = last if last else pg
        return {"list": [self._card(r) for r in rooms], "page": pg,
                "pagecount": pagecount, "limit": PAGE_SIZE, "total": total}

    def detailContent(self, ids):
        uid = str(ids[0] if isinstance(ids, list) and ids else ids).strip()
        # 先从当前页找信息，找不到就只给 uid
        r = {}
        try:
            rooms, _, _ = self._list(1)
            r = next((x for x in rooms if x["uid"] == uid), {})
        except Exception:
            pass
        nick = r.get("nick") or ("PandaTV " + uid)
        content = "房间：%s\n主播：%s\n分类：%s" % (uid, nick, r.get("cat", "-"))
        if r.get("users"):
            content += "\n在线：%s" % r["users"]
        if r.get("adult"):
            content += "\n（19+ 房间，可能需要登录 Cookie）"
        video = {
            "vod_id": uid,
            "vod_name": nick,
            "vod_pic": r.get("pic", ""),
            "vod_remarks": ("%s 人" % r["users"]) if r.get("users") else "直播中",
            "vod_content": content,
            "vod_play_from": "PandaTV",
            "vod_play_url": "HLS$" + uid,
        }
        return {"list": [video]}

    def playerContent(self, flag, id, vipFlags):
        uid = str(id or "").strip()
        url = self._play_url(uid)
        if not url:
            return {"parse": 0, "playUrl": "", "url": "", "header": ""}
        # IVS 强制校验 Origin，必须带上，否则 403
        header = {"User-Agent": UA, "Origin": SITE, "Referer": SITE + "/"}
        return {"parse": 0, "playUrl": "", "url": url, "header": json.dumps(header)}

    def searchContent(self, key, quick, pg="1"):
        kw = (key or "").strip().lower()
        if not kw:
            return {"list": []}
        hit = []
        for p in range(1, 4):
            rooms, _, _ = self._list(p)
            for r in rooms:
                if kw in r["nick"].lower() or kw in r["title"].lower():
                    hit.append(r)
            if not rooms:
                break
        return {"list": [self._card(r) for r in hit[:60]]}

    def localProxy(self, param):
        return None

    def isVideoFormat(self, url):
        return bool(url and ('.m3u8' in url or '.flv' in url))

    def manualVideoCheck(self):
        return False
