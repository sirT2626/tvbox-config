# -*- coding: utf-8 -*-
"""
Showroom（日本）直播 — CatVod / TVBox 爬虫

接口（参考 liuchuancong/pure_live 的 showroom_api.dart 复刻，AGPL-3.0）：
  目录  GET https://www.showroom-live.com/api/live/onlives
        一次返回 20 个分组（Popularity / Idol / Karaoke ...），约 800 个房间
        房间字段：room_id / room_url_key / main_name / genre_name / view_num / image
                  streaming_url_list —— 注意这里只有 hls quality=100（低清 _ll）
  流    GET https://www.showroom-live.com/api/live/streaming_url?room_id=<id>&abr_available=1
        → streaming_url_list：hls_all(自适应) / hls quality 1000(原始 ss) / 200(中 mm) / 100(低 ll) / webrtc
        原始画质只能在 streaming_url 拿，onlives 里那条是最低清

重要：CDN（showroom-txlive.com）有地区限制，非日本 IP 拉流会 403。
      WebRTC 那条 TVBox 播放不了，这里只用 HLS。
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

SITE = "https://www.showroom-live.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
DEBUG = True
PAGE_SIZE = 20
CACHE_TTL = 180

# 组名 → 中文（只保留常用的，其余不展示）
GENRE_CN = {
    # 英文（接口按 Accept-Language 可能回英文）
    "Popularity": "热门", "Idol": "偶像", "Karaoke": "卡拉OK", "Streamer": "主播",
    "Music": "音乐", "Model": "模特", "Virtual": "虚拟主播", "Voice Actor": "声优",
    "Talent": "艺人", "Comedian": "搞笑", "Actor": "演员", "Creator": "创作",
    "Announcer": "播音", "MEN'S": "男主播", "Game": "游戏", "Newcomer": "新人",
    "Birthday": "生日",
    # 日文（带 ja 语言头时回日文）
    "人気": "热门", "アイドル": "偶像", "カラオケ": "卡拉OK", "ライバー": "主播",
    "ミュージック": "音乐", "モデル": "模特", "バーチャル": "虚拟主播", "声優": "声优",
    "タレント": "艺人", "芸人": "搞笑", "お笑い": "搞笑", "俳優": "演员",
    "クリエイター": "创作", "アナウンサー": "播音", "メンズ": "男主播",
    "ゲーム": "游戏", "誕生日": "生日",
}
# 展示顺序（热门放第一）
GENRE_ORDER = ["热门", "偶像", "卡拉OK", "主播", "音乐", "模特", "虚拟主播", "声优", "艺人", "搞笑"]


def _dbg(*a):
    if DEBUG:
        try:
            print("[Showroom]", *a)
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
        return "Showroom"

    def init(self, extend=""):
        self.extend = extend or ""
        self.s = None
        if rq:
            self.s = rq.Session()
            self.s.headers.update({
                "User-Agent": UA,
                "Referer": SITE + "/",
                "Accept-Language": "ja,en;q=0.8,zh-CN;q=0.6",
            })
        _dbg("init ok（非日本 IP 拉流会 403）")

    # ---------- 网络 ----------
    def _get_json(self, path, params=None, timeout=20):
        if self.s is None:
            return {}
        try:
            r = self.s.get(SITE + path, params=params, timeout=timeout, verify=False)
            if r.status_code != 200:
                _dbg("http", r.status_code, path)
                return {}
            return r.json()
        except Exception as e:
            _dbg("err", e, path)
            return {}

    # ---------- 目录 ----------
    def _catalog(self):
        now = time.time()
        hit = self._CACHE.get("catalog")
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]
        j = self._get_json("/api/live/onlives", timeout=25)
        groups = j.get("onlives") or []
        # Popularity 组包含全部在播房间，其他组是它的子集，
        # 所以一个房间要记录它所属的「所有」组，不能按 rid 去重后只留第一组
        order, rooms = [], {}
        for g in groups:
            en = _text(g.get("genre_name"))
            cn = GENRE_CN.get(en, en)
            for x in (g.get("lives") or []):
                rid = str(x.get("room_id") or "").strip()
                if not rid:
                    continue
                if rid not in rooms:
                    hls = ""
                    for y in (x.get("streaming_url_list") or []):
                        if _text(y.get("type")) == "hls" and y.get("url"):
                            hls = _text(y.get("url"))
                            break
                    rooms[rid] = {
                        "rid": rid,
                        "key": _text(x.get("room_url_key")),
                        "name": _text(x.get("main_name")) or _text(x.get("room_name")) or ("Showroom " + rid),
                        "genres": [],
                        "view": _num(x.get("view_num")),
                        "pic": _text(x.get("image")),
                        "hls": hls,
                        "live_id": str(x.get("live_id") or ""),
                    }
                    order.append(rid)
                if cn and cn not in rooms[rid]["genres"]:
                    rooms[rid]["genres"].append(cn)
        out = [rooms[r] for r in order if r in rooms]
        if out:
            self._CACHE["catalog"] = (now, out)
        return out

    def _genres(self):
        rooms = self._catalog()
        # 热门（Popularity）就是全部，不再单列
        have = set()
        for r in rooms:
            for g in r.get("genres") or []:
                if not g or g == "热门" or g.startswith("New"):
                    continue
                have.add(g)
        got = [g for g in GENRE_ORDER if g in have]
        for g in have:
            if g not in got:
                got.append(g)
        return got

    # ---------- TVBox 接口 ----------
    def homeContent(self, filter):
        classes = [{"type_id": "all", "type_name": "全部直播"}]
        classes += [{"type_id": g, "type_name": g} for g in self._genres()]
        return {"class": classes, "filters": {}}

    def homeVideoContent(self):
        rooms = sorted(self._catalog(), key=lambda x: x["view"], reverse=True)
        return {"list": [self._card(r) for r in rooms[:20]]}

    @staticmethod
    def _card(r):
        genre = " / ".join([g for g in (r.get("genres") or [])
                            if g != "热门" and not g.startswith("New")])
        remarks = ("%s 人" % r["view"]) if r["view"] else genre
        return {
            "vod_id": r["rid"],
            "vod_name": r["name"],
            "vod_pic": r.get("pic", ""),
            "vod_remarks": remarks,
            "vod_content": genre,
        }

    def categoryContent(self, tid, pg, filter, extend):
        try:
            pg = int(pg or 1)
        except Exception:
            pg = 1
        rooms = self._catalog()
        if tid and tid != "all":
            rooms = [x for x in rooms if tid in (x.get("genres") or [])]
        rooms = sorted(rooms, key=lambda x: x["view"], reverse=True)
        total = len(rooms)
        start = (pg - 1) * PAGE_SIZE
        page = rooms[start:start + PAGE_SIZE] if start < total else []
        pagecount = (total + PAGE_SIZE - 1) // PAGE_SIZE if total else 1
        return {"list": [self._card(r) for r in page], "page": pg,
                "pagecount": pagecount, "limit": PAGE_SIZE, "total": total}

    def _find(self, rid):
        for r in self._catalog():
            if r["rid"] == rid:
                return r
        return {}

    def detailContent(self, ids):
        rid = str(ids[0] if isinstance(ids, list) and ids else ids).strip()
        r = self._find(rid) or {"rid": rid, "name": "Showroom " + rid, "genres": [], "view": 0, "pic": ""}
        genre = " / ".join([g for g in (r.get("genres") or [])
                            if g != "热门" and not g.startswith("New")]) or "-"
        content = "房间：%s\n主播：%s\n分类：%s" % (rid, r.get("name", "-"), genre)
        if r.get("view"):
            content += "\n在线：%s" % r["view"]
        content += "\n（CDN 有地区限制，需要日本 IP）"
        video = {
            "vod_id": rid,
            "vod_name": r.get("name", "") or ("Showroom " + rid),
            "vod_pic": r.get("pic", ""),
            "vod_remarks": ("%s 人" % r["view"]) if r.get("view") else "直播中",
            "vod_content": content,
            "vod_play_from": "Showroom",
            "vod_play_url": "原画$%s|ss#自适应$%s|all" % (rid, rid),
        }
        return {"list": [video]}

    def playerContent(self, flag, id, vipFlags):
        raw = str(id or "").strip()
        mode = "ss"
        if "|" in raw:
            rid, mode = raw.split("|", 1)
        else:
            rid = raw
        # onlives 里的 hls 是最低清（_ll），必须问 streaming_url 拿原始画质
        j = self._get_json("/api/live/streaming_url",
                           params={"room_id": rid, "abr_available": "1"})
        hls, alls = [], ""
        for x in (j.get("streaming_url_list") or []):
            u = _text(x.get("url"))
            t = _text(x.get("type"))
            if not u:
                continue
            if t == "hls":
                hls.append((_num(x.get("quality")), u))
            elif t == "hls_all" and not alls:
                alls = u
        # 原画线路用固定清晰度的 media playlist（_ss，标准分片）
        # 自适应线路用 hls_all（master playlist，部分播放器可能不认）
        hls.sort(key=lambda x: x[0], reverse=True)
        best = hls[0][1] if hls else ""
        if mode == "all":
            url = alls or best
        else:
            url = best or alls
        if not url:
            url = (self._find(rid) or {}).get("hls", "")
        if not url:
            return {"parse": 0, "playUrl": "", "url": "", "header": ""}
        header = {"User-Agent": UA, "Referer": SITE + "/"}
        return {"parse": 0, "playUrl": "", "url": url, "header": json.dumps(header)}

    def searchContent(self, key, quick, pg="1"):
        kw = (key or "").strip().lower()
        if not kw:
            return {"list": []}
        hit = [r for r in self._catalog()
               if kw in r["name"].lower() or kw in " ".join(r.get("genres") or []).lower()]
        return {"list": [self._card(r) for r in hit[:60]]}

    def localProxy(self, param):
        return None

    def isVideoFormat(self, url):
        return bool(url and ('.m3u8' in url or '.flv' in url))

    def manualVideoCheck(self):
        return False
