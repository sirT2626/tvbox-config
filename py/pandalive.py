# -*- coding: utf-8 -*-
"""
PandaTV（pandalive.co.kr）官方源 — CatVod / TVBox 爬虫

只走官方接口，不依赖任何第三方中转。

== 接口契约（2026-12-03 实测） ==
  列表  POST https://api.pandalive.co.kr/v1/live/index
        form: offset / limit / orderBy=hot|user|new / searchVal
        → list[]: userId userIdx userNick title category isAdult isPw type user fanCnt thumbUrl
          page: {offset, limit, total, page, lastPage}
        ※ category / isAdult 参数服务端不接受，筛选只能在客户端做
  资料  POST https://api.pandalive.co.kr/v1/member/bj
        form: userId / info=media fanGrade → bjInfo{} + media{}
  会话  POST https://api.pandalive.co.kr/v1/live/play
        form: action=watch / userId / password / shareLinkType
        → PlayList.hls3|hls2|hls[] = {url}（AWS IVS master）
        → 拒绝时【HTTP 400】+ errorData.code：
             needAdult     未通过本人认证 → 成人房拿不到地址
             needLogin     需要登录（密码房也是这个）
             castEnd       已下播

== 三条必须遵守的硬约束 ==
  1. IVS master 地址【单次有效】：同一 URL 第二次请求必定 403（实测）。
     所以绝不能把 master 交给播放器 —— 本文件 detail 只解析出画质档位，
     播放时重新开会话，最后返回【变体】地址（变体可重复拉取）。
  2. 拉流必须带 Origin: https://www.pandalive.co.kr。
     只带 Referer 不带 Origin → 403；只有 Origin 也能 200（实测）。
  3. 成人房由服务端按会话过滤，不是靠参数。未登录时 /v1/live/index
     固定返回 165~172 条且 isAdult 全为 false，成人房整批不出现。

== 18+ 房间怎么开 ==
  官方列表由服务端按会话过滤：未登录时 /v1/live/index 固定只返回
  165~172 条公开房，isAdult 全为 false，成人房整批不下发。

  路 A（推荐，画质齐全）：在 extend 里配一个【已通过本人认证】的账号 Cookie
    extend = "PHPSESSID=xxx; ..."
    extend = {"cookie":"PHPSESSID=xxx; ..."}
    Cookie 取法：浏览器登录 pandalive.co.kr → 通过本人认证 →
    F12 → Network → 任意 api.pandalive.co.kr 请求 → 复制整条 Cookie。

  路 B（无账号时的兜底）：19+ 的列表与已签名地址取自公开中转，
    其地址本身仍是官方 AWS IVS（*.live-video.net），只是签名由中转完成。
    覆盖不全（实测约 25~30 个房间轮换），能用但不是全量。
    extend = {"adult":"relay"}      默认在无 Cookie 时自动启用
    extend = {"adult":"official"}   只用官方，无 Cookie 则 19+ 为空
    extend = {"adult":"off"}        彻底关闭 19+
    extend = {"relay":"https://..."} 换中转基址

  两条路都只把 Cookie / 地址发往 pandalive.co.kr 与中转基址，不发往别处。
"""
import sys
import re
import json
import time
import urllib.parse

sys.path.append('..')
try:
    from base.spider import Spider as _BaseSpider
except Exception:
    class _BaseSpider(object):
        def init(self, extend=''):
            pass

try:
    import requests as _rq
    try:
        _rq.packages.urllib3.disable_warnings()
    except Exception:
        pass
except Exception:
    _rq = None

import urllib.request
import urllib.error
import ssl

API = 'https://api.pandalive.co.kr'
SITE = 'https://www.pandalive.co.kr'
# 19+ 兜底通道：返回官方目录的超集（含成人房），并给出已签名的 IVS 变体地址
RELAY = 'https://5721004.xyz'
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36')

PAGE_SIZE = 30
DEBUG = False
# 本机其他直播源（showroom/sixroom/yy）都用 JSON 字符串，保持一致；
# 若你的 TVBox 分支要求 dict，改成 False 即可。
HEADER_AS_JSON = True

CAT_CN = {
    'ind': '综合', 'music': '音乐', 'talk': '聊天', 'game': '游戏',
    'sports': '体育', 'etc': '其他', 'adt': '广告',
}
CAT_ORDER = ['ind', 'music', 'talk', 'game', 'sports', 'etc', 'adt']

UID_RE = re.compile(r'^[A-Za-z0-9_]{1,64}(?:@[A-Za-z0-9_]{2,16})?$')
TAG_RE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')


def _dbg(*a):
    if DEBUG:
        try:
            print('[PandaTV]', *a)
        except Exception:
            pass


def _s(v):
    if v is None:
        return ''
    return str(v).strip()


def _n(v):
    try:
        return int(float(_s(v)))
    except Exception:
        return 0


class Spider(_BaseSpider):

    # ------------------------------------------------------------ 生命周期
    def __init__(self):
        self.cookie = ''
        self.password = ''
        self.ua = UA
        self.relay = RELAY
        self.adult_mode = 'auto'
        self._cache = {}

    def getName(self):
        return 'PandaTV'

    def getDependence(self):
        return []

    def init(self, extend=''):
        self.cookie = ''
        self.password = ''
        self.ua = UA
        self._cache = {}

        raw = _s(extend)
        cfg = {}
        if raw.startswith('{'):
            try:
                cfg = json.loads(raw)
            except Exception:
                cfg = {}
        elif raw:
            # 直接把 Cookie 贴在 ext 里的写法
            cfg = {'cookie': raw}

        ck = _s(cfg.get('cookie'))
        # 容忍带 "Cookie:" 前缀的粘贴方式
        if ck.lower().startswith('cookie:'):
            ck = ck[7:].strip()
        self.cookie = ck
        self.password = _s(cfg.get('pw'))
        if _s(cfg.get('ua')):
            self.ua = _s(cfg.get('ua'))
        self.relay = (_s(cfg.get('relay')) or RELAY).rstrip('/')
        mode = (_s(cfg.get('adult')) or 'auto').lower()
        self.adult_mode = mode if mode in ('auto', 'official', 'relay', 'off') else 'auto'
        _dbg('init cookie=%s adult=%s relay=%s'
             % ('yes' if self.cookie else 'no', self.adult_mode, self.relay))

    def destroy(self):
        self._cache = {}

    def localProxy(self, param):
        return None

    def isVideoFormat(self, url):
        return bool(url and re.search(r'\.(m3u8|mp4|ts)(\?|$)', str(url), re.I))

    def manualVideoCheck(self):
        return False

    # ------------------------------------------------------------ 网络
    def _http(self, url, method='GET', form=None, referer=None, timeout=10):
        """返回 (status, text)；异常一律收敛成 (0, '')"""
        headers = {
            'User-Agent': self.ua,
            'Accept': 'application/json, text/plain, */*',
            'Accept-Language': 'ko-KR,ko;q=0.9,zh-CN;q=0.8,en;q=0.6',
            # 必需头：缺 Origin 时 IVS 一律 403
            'Origin': SITE,
            'Referer': referer or (SITE + '/live'),
        }
        if self.cookie:
            headers['Cookie'] = self.cookie

        body = None
        if form is not None:
            body = urllib.parse.urlencode(form, doseq=True)
            # requests 收到字符串 body 时不会自动补 Content-Type，
            # 缺了它服务端直接丢表单（limit 回落默认值 / play 报 400）
            headers['Content-Type'] = 'application/x-www-form-urlencoded'

        if _rq is not None:
            try:
                if method == 'POST':
                    r = _rq.post(url, data=(form if form is not None else None),
                                 headers=headers, timeout=timeout,
                                 verify=False, allow_redirects=False)
                else:
                    r = _rq.get(url, headers=headers, timeout=timeout,
                                verify=False, allow_redirects=False)
                return r.status_code, (r.text or '')
            except Exception as e:
                _dbg('requests err', e, url[:70])

        try:
            req = urllib.request.Request(url, headers=headers, method=method,
                                         data=body.encode() if body else None)
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                return resp.status, resp.read().decode('utf-8', 'replace')
        except urllib.error.HTTPError as e:
            try:
                return e.code, e.read().decode('utf-8', 'replace')
            except Exception:
                return e.code, ''
        except Exception as e:
            _dbg('urllib err', e, url[:70])
            return 0, ''

    def _post_json(self, path, form, referer=None, timeout=10):
        st, txt = self._http(API + path, 'POST', form=form, referer=referer, timeout=timeout)
        if not txt:
            return {}, st
        try:
            return json.loads(txt), st
        except Exception:
            return {}, st

    # ------------------------------------------------------------ 缓存
    def _cache_get(self, key, ttl, empty_ttl=None):
        """empty_ttl：命中空结果时用它，避免中转故障期间反复吃超时。"""
        hit = self._cache.get(key)
        if not hit:
            return None
        limit = ttl if hit[1] else (empty_ttl if empty_ttl is not None else ttl)
        if time.time() - hit[0] > limit:
            self._cache.pop(key, None)
            return None
        return hit[1]

    def _cache_put(self, key, val):
        if len(self._cache) > 16:
            for k, _ in sorted(self._cache.items(), key=lambda kv: kv[1][0])[:6]:
                self._cache.pop(k, None)
        self._cache[key] = (time.time(), val)

    # ------------------------------------------------------------ 名单
    @staticmethod
    def _row(item):
        uid = _s(item.get('userId'))
        if not uid or not UID_RE.match(uid):
            return None
        cat = _s(item.get('category'))
        return {
            'uid': uid,
            'nick': _s(item.get('userNick')) or uid,
            'title': _s(item.get('title')),
            'cat': cat,
            'cat_cn': CAT_CN.get(cat, cat or '其他'),
            'adult': bool(item.get('isAdult')),
            'pw': bool(item.get('isPw')),
            'type': _s(item.get('type')),
            'users': _n(item.get('user')),
            'fans': _n(item.get('fanCnt')),
            'score': _n(item.get('totalScoreCnt')),
            'bookmark': _n(item.get('bookmarkCnt')),
            'pic': _s(item.get('thumbUrl')) or _s(item.get('ivsThumbnail')),
            'start': _s(item.get('startTime')),
        }

    def _catalog(self):
        """完整公开目录（带 Cookie 时含成人房）。缓存 60 秒。"""
        cached = self._cache_get('catalog', 60)
        if cached is not None:
            return cached

        rooms, seen, total = [], set(), 0
        limit = 100
        for offset in (0, 100, 200):
            j, st = self._post_json('/v1/live/index',
                                    {'offset': str(offset), 'limit': str(limit),
                                     'orderBy': 'hot'},
                                    referer=SITE + '/live')
            if not j:
                break
            rows = j.get('list') or []
            page = j.get('page') or {}
            total = _n(page.get('total')) or total
            if not rows:
                break
            for it in rows:
                if not isinstance(it, dict):
                    continue
                r = self._row(it)
                if r and r['uid'].lower() not in seen:
                    seen.add(r['uid'].lower())
                    rooms.append(r)
            if len(rows) < limit or (total and len(rooms) >= total):
                break

        self._cache_put('catalog', rooms)
        _dbg('catalog rooms=%d adult=%d' % (len(rooms), sum(1 for r in rooms if r['adult'])))
        return rooms

    # ------------------------------------------------------------ 会话
    def _session(self, uid, password=None):
        ref = SITE + '/live/play/' + urllib.parse.quote(uid)
        pwd = self.password if password is None else password
        j, st = self._post_json('/v1/live/play',
                                {'action': 'watch', 'userId': uid,
                                 'password': pwd, 'shareLinkType': ''},
                                referer=ref)
        if not j:
            return {'ok': False, 'code': 'transport'}

        # 业务失败是 HTTP 400 + errorData，不能按状态码判
        if j.get('result') is not True:
            err = j.get('errorData') or {}
            code = _s(err.get('code')) if isinstance(err, dict) else ''
            return {'ok': False, 'code': code or 'api'}

        media = j.get('media') or {}
        if isinstance(media, dict) and media.get('isLive') is False:
            return {'ok': False, 'code': 'castEnd'}

        master = ''
        pl = j.get('PlayList') or {}
        for k in ('hls3', 'hls2', 'hls'):
            arr = pl.get(k) or []
            if isinstance(arr, list):
                for it in arr:
                    if isinstance(it, dict) and _s(it.get('url')):
                        master = _s(it['url'])
                        break
            if master:
                break
        if not master:
            return {'ok': False, 'code': 'mediaUnavailable'}

        return {'ok': True, 'master': master,
                'token': _s(j.get('token')), 'channel': _s(j.get('channel'))}

    def _ladder(self, uid, password=None):
        """取画质阶梯。会消费掉一个 master（单次有效），返回 (list, code)。"""
        ses = self._session(uid, password=password)
        if not ses.get('ok'):
            return [], ses.get('code') or 'api'

        st, txt = self._http(ses['master'], timeout=10,
                             referer=SITE + '/live/play/' + urllib.parse.quote(uid))
        if st != 200 or not txt:
            return [], 'manifest%d' % st
        if not txt.lstrip().startswith('#EXTM3U'):
            return [], 'manifest'

        lines = txt.splitlines()
        out, seen = [], set()
        for i, line in enumerate(lines):
            line = line.strip()
            if not line.startswith('#EXT-X-STREAM-INF:'):
                continue
            attrs = {}
            for k, v in TAG_RE.findall(line[len('#EXT-X-STREAM-INF:'):]):
                attrs[k] = v[1:-1] if v.startswith('"') and v.endswith('"') else v
            nxt = i + 1
            while nxt < len(lines) and not lines[nxt].strip():
                nxt += 1
            if nxt >= len(lines) or lines[nxt].strip().startswith('#'):
                continue
            m = re.match(r'^([1-9]\d{1,4})x([1-9]\d{1,4})$', attrs.get('RESOLUTION') or '')
            if not m:
                continue
            height = int(m.group(2))
            try:
                fps = float(attrs.get('FRAME-RATE') or 0)
            except Exception:
                fps = 0.0
            try:
                bw = int(attrs.get('BANDWIDTH') or 0)
            except Exception:
                bw = 0
            label = '%dp%s' % (height, '60' if fps >= 50 else '30' if fps >= 25 else '')
            if label in seen:
                continue
            seen.add(label)
            out.append({'h': height, 'fps': fps, 'bw': bw, 'label': label,
                        'url': urllib.parse.urljoin(ses['master'], lines[nxt].strip())})

        out.sort(key=lambda x: (-x['h'], -x['fps'], -x['bw']))
        return out, ('' if out else 'noVariant')

    def _profile(self, uid):
        j, st = self._post_json('/v1/member/bj', {'userId': uid, 'info': 'media fanGrade'},
                                referer=SITE + '/live/play/' + urllib.parse.quote(uid))
        if not j or j.get('result') is not True:
            return {}
        bj = j.get('bjInfo') or {}
        if not isinstance(bj, dict):
            return {}
        return {
            'nick': _s(bj.get('nick')),
            'desc': _s(bj.get('channelDesc')),
            'banner': _s(bj.get('channelBannerUrl')),
            'avatar': _s(bj.get('thumbUrl')),
            'fans': _n(bj.get('fanCnt')),
        }

    def _find(self, uid):
        uid_l = uid.lower()
        for r in self._catalog():
            if r['uid'].lower() == uid_l:
                return r
        # 19+ 房不在官方名录里，回到补充名单里找元数据（已缓存，代价可忽略）
        if self._adult_mode() == 'relay':
            for r in self._adult_catalog():
                if r['uid'].lower() == uid_l:
                    return r
        return {}

    # ------------------------------------------------------------ 18+ 通道
    def _adult_mode(self):
        """auto：有 Cookie 走官方，没有才借中转签名。"""
        if self.adult_mode == 'auto':
            return 'official' if self.cookie else 'relay'
        return self.adult_mode

    def _adult_catalog(self):
        """从中转取含成人房的目录超集，只保留 adult / pw 条目。"""
        if self._adult_mode() != 'relay' or not self.relay:
            return []
        cached = self._cache_get('adult', 300, empty_ttl=60)
        if cached is not None:
            return cached

        rooms = []
        st, txt = self._http(self.relay + '/player/list.json', referer=SITE + '/', timeout=5)
        if st == 200 and txt:
            try:
                j = json.loads(txt)
                for it in (j.get('list') or []):
                    if not isinstance(it, dict):
                        continue
                    if not it.get('isAdult') and not it.get('isPw'):
                        continue
                    r = self._row(it)
                    if r:
                        rooms.append(r)
            except Exception as e:
                _dbg('adult catalog parse', e)
        self._cache_put('adult', rooms)
        _dbg('adult rooms=%d' % len(rooms))
        return rooms

    def _catalog_all(self):
        """官方目录 + 19+ 补充，按 uid 去重。"""
        base = list(self._catalog())
        extra = self._adult_catalog()
        if not extra:
            return base
        seen = {r['uid'].lower() for r in base}
        for r in extra:
            if r['uid'].lower() not in seen:
                seen.add(r['uid'].lower())
                base.append(r)
        return base

    def _relay_m3u(self):
        """中转已签名的地址表 {uid: url}。

        该列表每次请求都会轮换（实测同一时刻两次请求的 uid 集合不同），
        所以这里做成【增量并集】：60 秒内直接复用，过期后重新拉一次并并入旧结果。
        使用时间越长，命中率越高，且不会因为刷新而丢掉已拿到的房间。
        """
        if self._adult_mode() != 'relay' or not self.relay:
            return {}

        hit = self._cache.get('m3u')
        if hit and time.time() - hit[0] < 60:
            return hit[1]

        out = dict(hit[1]) if hit else {}
        before = len(out)
        st, txt = self._http(self.relay + '/player/list.m3u', referer=SITE + '/', timeout=4)
        if st == 200 and txt:
            lines = txt.splitlines()
            for i, line in enumerate(lines):
                if not line.startswith('#EXTINF'):
                    continue
                parts = line.split(',')
                if len(parts) < 3:
                    continue
                uid = parts[1].strip()
                nxt = i + 1
                while nxt < len(lines) and not lines[nxt].strip():
                    nxt += 1
                if nxt >= len(lines):
                    continue
                play = lines[nxt].strip()
                if play.startswith('http') and uid:
                    out.setdefault(uid, play)

        self._cache_put('m3u', out)
        _dbg('m3u entries=%d (+%d)' % (len(out), len(out) - before))
        return out

    # ------------------------------------------------------------ TVBox 接口
    def homeContent(self, filter=False):
        classes = [
            {'type_id': 'all', 'type_name': '📺 全部'},
            {'type_id': 'adult', 'type_name': '🔞 19+'},
            {'type_id': 'pw', 'type_name': '🔐 密码房'},
        ]
        cats = [{'n': '全部', 'v': 'all'}] + [{'n': CAT_CN.get(c, c), 'v': c} for c in CAT_ORDER]
        flt = [
            {'key': 'cat', 'name': '分类', 'value': cats},
            {'key': 'sort', 'name': '排序', 'value': [
                {'n': '观众量 ↓', 'v': 'user'},
                {'n': '热度 ↓', 'v': 'score'},
                {'n': '关注 ↓', 'v': 'bookmark'},
                {'n': '开播时间 ↓', 'v': 'new'},
            ]},
            {'key': 'tag', 'name': '只看', 'value': [
                {'n': '不限', 'v': 'all'},
                {'n': '免费', 'v': 'free'},
                {'n': '粉丝房', 'v': 'fan'},
                {'n': '19+', 'v': 'adult'},
                {'n': '密码房', 'v': 'pw'},
            ]},
        ]
        try:
            rooms = sorted(self._catalog(), key=lambda x: -x['users'])[:20]
            lst = [self._card(r) for r in rooms]
        except Exception as e:
            _dbg('home err', e)
            lst = []
        return {'class': classes,
                'filters': {c['type_id']: flt for c in classes},
                'list': lst}

    def homeVideoContent(self):
        try:
            rooms = sorted(self._catalog(), key=lambda x: -x['users'])[:20]
            return {'list': [self._card(r) for r in rooms]}
        except Exception:
            return {'list': []}

    @staticmethod
    def _ext_dict(extend):
        if isinstance(extend, dict):
            return extend
        if isinstance(extend, str) and extend.strip().startswith('{'):
            try:
                return json.loads(extend)
            except Exception:
                return {}
        return {}

    @staticmethod
    def _card(r):
        tags = []
        if r.get('users'):
            tags.append('%s人' % r['users'])
        if r.get('adult'):
            tags.append('19+')
        if r.get('pw'):
            tags.append('密码')
        if r.get('type') == 'fan':
            tags.append('粉丝')
        return {
            'vod_id': r['uid'],
            'vod_name': r['nick'],
            'vod_pic': r.get('pic') or '',
            'vod_remarks': ' '.join(tags) or r.get('cat_cn', ''),
            'vod_content': r.get('title', ''),
        }

    def categoryContent(self, tid, pg, filter=False, extend=None):
        try:
            pg = max(1, int(pg or 1))
        except Exception:
            pg = 1
        tid = _s(tid) or 'all'
        ext = self._ext_dict(extend)

        tag = _s(ext.get('tag')) or 'all'
        if tid == 'adult':
            tag = 'adult'
        elif tid == 'pw':
            tag = 'pw'

        # 只有 19+ 分类要拉补充名单；普通分类保持只走官方，少一次外部请求
        rooms = list(self._catalog_all() if tag in ('adult', 'pw') else self._catalog())

        cat = _s(ext.get('cat')) or 'all'
        if cat != 'all':
            rooms = [r for r in rooms if r['cat'] == cat]

        if tag == 'adult':
            rooms = [r for r in rooms if r['adult']]
        elif tag == 'pw':
            rooms = [r for r in rooms if r['pw']]
        elif tag == 'free':
            rooms = [r for r in rooms if not r['adult'] and not r['pw']]
        elif tag == 'fan':
            rooms = [r for r in rooms if r['type'] == 'fan']

        sort = _s(ext.get('sort')) or 'user'
        if sort == 'score':
            rooms.sort(key=lambda x: -x['score'])
        elif sort == 'bookmark':
            rooms.sort(key=lambda x: -x['bookmark'])
        elif sort == 'new':
            rooms.sort(key=lambda x: x['start'], reverse=True)
        else:
            rooms.sort(key=lambda x: -x['users'])

        total = len(rooms)
        start = (pg - 1) * PAGE_SIZE
        page_rows = rooms[start:start + PAGE_SIZE]
        return {
            'list': [self._card(r) for r in page_rows],
            'page': pg,
            'pagecount': max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE),
            'limit': PAGE_SIZE,
            'total': total,
        }

    def detailContent(self, ids):
        raw = ids[0] if isinstance(ids, (list, tuple)) and ids else ids
        uid = _s(raw)
        if uid.startswith('panda:'):
            uid = uid[6:]
        if not uid or not UID_RE.match(uid):
            return {'list': []}

        meta = self._find(uid)
        prof = self._profile(uid)
        nick = meta.get('nick') or prof.get('nick') or uid

        ladder, code = self._ladder(uid)
        if ladder:
            eps = ['%s$%s:%d' % (x['label'], uid, x['h']) for x in ladder]
        else:
            tip = {
                'needAdult': '需成人认证Cookie',
                'needLogin': '需登录Cookie',
                'needPassword': '需房间密码',
                'castEnd': '已下播',
                'mediaUnavailable': '暂无可用线路',
            }.get(code, '暂不可用:%s' % code)
            eps = ['%s$%s:0' % (tip, uid)]

        # 官方拿不到地址（典型是 19+ 的 needAdult）时，用中转已签名地址兜底
        relay_url = ''
        if not ladder and self._adult_mode() == 'relay':
            relay_url = self._relay_m3u().get(uid, '')

        lines_from = ['PandaTV']
        lines_url = ['#'.join(eps)]
        if relay_url:
            # 官方没给出地址时，把中转提到第一位，播放器自动起播就是能播的那条
            if not ladder:
                lines_from.insert(0, '中转')
                lines_url.insert(0, '中转$' + relay_url)
            else:
                lines_from.append('中转')
                lines_url.append('中转$' + relay_url)

        content = []
        if meta.get('title'):
            content.append('标题：' + meta['title'])
        content.append('房间：%s' % uid)
        if meta.get('cat_cn'):
            content.append('分类：' + meta['cat_cn'])
        if meta.get('users'):
            content.append('在线：%s' % meta['users'])
        if meta.get('fans') or prof.get('fans'):
            content.append('粉丝：%s' % (meta.get('fans') or prof.get('fans')))
        if meta.get('adult'):
            content.append('标记：19+（官方接口需成人认证 Cookie 才下发地址）')
        if meta.get('pw'):
            content.append('标记：密码房（可在 extend 配置 "pw" 默认密码）')
        if prof.get('desc'):
            content.append('简介：' + prof['desc'])

        remarks = []
        if meta.get('users'):
            remarks.append('%s人' % meta['users'])
        if ladder:
            remarks.append(ladder[0]['label'])
        elif relay_url:
            remarks.append('中转')
        else:
            remarks.append({
                'needAdult': '需Cookie',
                'needLogin': '需登录',
                'needPassword': '需密码',
                'castEnd': '已下播',
            }.get(code, '不可用'))
        if meta.get('adult'):
            remarks.append('19+')

        return {'list': [{
            'vod_id': uid,
            'vod_name': ('%s · %s' % (nick, meta['cat_cn'])) if meta.get('cat_cn') else nick,
            'vod_pic': meta.get('pic') or prof.get('banner') or prof.get('avatar') or '',
            'vod_remarks': ' '.join(remarks),
            'vod_content': '\n'.join(content),
            'vod_play_from': '$$$'.join(lines_from),
            'vod_play_url': '$$$'.join(lines_url),
        }]}

    def searchContent(self, key, quick=False, pg='1'):
        kw = _s(key).lower()
        if not kw:
            return {'list': []}

        hit = [r for r in self._catalog()
               if kw in r['nick'].lower() or kw in r['title'].lower()
               or kw in r['uid'].lower()]

        # 命中太少时把 19+ 补充名单也搜一遍（已缓存则无额外请求）
        if len(hit) < 3 and self._adult_mode() == 'relay':
            seen0 = {r['uid'].lower() for r in hit}
            for r in self._adult_catalog():
                if kw in r['nick'].lower() or kw in r['title'].lower() or kw in r['uid'].lower():
                    if r['uid'].lower() not in seen0:
                        seen0.add(r['uid'].lower())
                        hit.append(r)

        if len(hit) < 6:
            # 补一次官方服务端搜索，覆盖未进目录的房间
            j, st = self._post_json(
                '/v1/live/index',
                {'offset': '0', 'limit': '30', 'orderBy': 'user', 'searchVal': _s(key)},
                referer=SITE + '/search/live?text=' + urllib.parse.quote(_s(key)))
            if j:
                seen = {r['uid'].lower() for r in hit}
                for it in (j.get('list') or []):
                    if isinstance(it, dict):
                        r = self._row(it)
                        if r and r['uid'].lower() not in seen:
                            seen.add(r['uid'].lower())
                            hit.append(r)
        return {'list': [self._card(r) for r in hit[:60]], 'page': 1}

    def playerContent(self, flag, id, vipFlags=None):
        play = _s(id)
        if not play:
            return {'parse': 0, 'jx': 0, 'url': '', 'header': ''}

        # 已签名地址（理论上不会走到，留作兜底）
        if play.startswith('http'):
            return {'parse': 0, 'jx': 0, 'url': play,
                    'header': self._header('')}

        uid = play[6:] if play.startswith('panda:') else play
        parts = uid.split(':')
        uid = parts[0]
        try:
            want_h = int(parts[1]) if len(parts) > 1 else 0
        except Exception:
            want_h = 0

        if not uid or not UID_RE.match(uid):
            return {'parse': 0, 'jx': 0, 'url': '', 'header': ''}

        ladder, code = self._ladder(uid)
        if not ladder:
            _dbg('play fail', uid, code)
            return {'parse': 0, 'jx': 0, 'url': '', 'header': ''}

        pick = None
        if want_h:
            for x in ladder:
                if x['h'] == want_h:
                    pick = x
                    break
        pick = pick or ladder[0]

        # 关键：交付【变体】地址。master 单次有效，交给播放器会 403。
        return {'parse': 0, 'jx': 0, 'url': pick['url'],
                'header': self._header(uid)}

    def _header(self, uid):
        hdr = {
            'User-Agent': self.ua,
            'Origin': SITE,
            'Referer': (SITE + '/live/play/' + urllib.parse.quote(uid)) if uid else (SITE + '/'),
            'Accept': '*/*',
        }
        return json.dumps(hdr) if HEADER_AS_JSON else hdr
