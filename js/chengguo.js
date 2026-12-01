/* ==================================================================
 * 橙果短剧（chengguodj.com）—— TVBox / FongMi JS 爬虫源
 *
 * 由 widgets.fwd 里的 forward.chengguo.tut（宝宝巴士）移植而来：
 *  1. Widget.http.get -> req()/fetch() 回退，去掉 Widget 运行时依赖
 *  2. WidgetMetadata.modules -> 标准 class 分类（tid 直接用路径名）
 *  3. Widget 结构 -> TVBox vod_* 字段
 *  4. link 里带 path||title||pic，detail 不必二次列表请求；同时兼容
 *     仓库里 py 源生成的 drama_<slug> 形式
 *  5. 封面保留站内 /_img/<b64url> 反代（站点 CDN 直连是加密字节）
 *
 * 接口（type:5 JS 爬虫）：init / home / category / detail / search / play
 * ================================================================== */

const SITE = 'https://chengguodj.com';
const UA = 'Mozilla/5.0 (iPhone; CPU iPhone OS 16_6_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1';
const PLAY_FROM = '橙果短剧';

let SITE_URL = SITE;
let PAGE_CACHE = {};   // tid -> 真实总页数

/* ---------------- 网络层：req 优先，fetch 兜底 ---------------- */

function HEADERS(ref) {
    return {
        'User-Agent': UA,
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'zh-CN,zh;q=0.9',
        'Referer': ref || SITE_URL + '/'
    };
}

async function http(url, opt) {
    opt = opt || {};
    if (typeof req === 'function') {
        try {
            const res = await req(url, { headers: HEADERS(opt.ref), timeout: opt.timeout || 15000 });
            return res && res.content !== undefined ? String(res.content) : '';
        } catch (e) { /* 落到 fetch */ }
    }
    if (typeof fetch === 'function') {
        const r = await fetch(url, { method: 'GET', headers: HEADERS(opt.ref) });
        return await r.text();
    }
    throw new Error('当前环境没有 req() 也没有 fetch()');
}

async function fetchHtml(url) {
    return await http(url);
}

/* ---------------- 工具 ---------------- */

function t(v) { return String(v == null ? '' : v).trim(); }

function deEsc(u) {
    return t(u)
        .replace(/\\u002[fF]/g, '/')
        .replace(/\\u0026/g, '&')
        .replace(/\\\//g, '/');
}

function absUrl(u) {
    u = deEsc(u);
    if (!u) return '';
    if (u.indexOf('//') === 0) return 'https:' + u;
    if (u.indexOf('http') === 0) return u;
    if (u.charAt(0) === '/') return SITE_URL + u;
    return SITE_URL + '/' + u;
}

function base64UrlEncode(str) {
    const chars = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
    const utf8 = unescape(encodeURIComponent(str));
    let out = '';
    for (let i = 0; i < utf8.length; i += 3) {
        const c1 = utf8.charCodeAt(i);
        const c2 = i + 1 < utf8.length ? utf8.charCodeAt(i + 1) : 0;
        const c3 = i + 2 < utf8.length ? utf8.charCodeAt(i + 2) : 0;
        const e1 = c1 >> 2;
        const e2 = ((c1 & 3) << 4) | (c2 >> 4);
        let e3 = ((c2 & 15) << 2) | (c3 >> 6);
        let e4 = c3 & 63;
        if (i + 1 >= utf8.length) { e3 = 64; e4 = 64; }
        else if (i + 2 >= utf8.length) { e4 = 64; }
        out += chars.charAt(e1) + chars.charAt(e2)
            + (e3 === 64 ? '=' : chars.charAt(e3))
            + (e4 === 64 ? '=' : chars.charAt(e4));
    }
    return out.replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/g, '');
}

/* 站点封面 CDN 直连拿到的是加密字节，必须走站内 /_img/<b64url> */
function proxyImg(raw) {
    const u = absUrl(raw);
    if (!u) return '';
    if (u.indexOf(SITE_URL + '/_img/') === 0) return u;
    try { return SITE_URL + '/_img/' + base64UrlEncode(u); }
    catch (e) { return u; }
}

function isBadPic(u) {
    u = t(u);
    return !u || /social-default|shared\/logo|logo\.png|placeholder|default\.(jpg|png)/i.test(u);
}

/* ---------------- Nuxt 数据解析 ---------------- */

function parseNuxtArr(html) {
    const m = String(html || '').match(/<script[^>]+id=["']__NUXT_DATA__["'][^>]*>([\s\S]*?)<\/script>/i);
    if (!m) return null;
    try { return JSON.parse(t(m[1])); }
    catch (e) { return null; }
}

function nuxtVal(arr, idx) {
    if (typeof idx === 'number' && idx >= 0 && idx < arr.length) return arr[idx];
    return idx;
}

/* 把 Nuxt 扁平数组按引用还原成对象（还原 source_url / cover 等） */
function resolve(arr, i, depth) {
    depth = depth || 0;
    if (depth > 8 || typeof i !== 'number' || i < 0 || i >= arr.length) return i;
    const v = arr[i];
    if (v && typeof v === 'object' && !Array.isArray(v)) {
        const o = {};
        Object.keys(v).forEach(function (k) {
            o[k] = resolve(arr, v[k], depth + 1);
        });
        return o;
    }
    if (Array.isArray(v)) {
        if (v.length && typeof v[0] === 'number') return v.map(function (x) { return resolve(arr, x, depth + 1); });
        return v;
    }
    return v;
}

function findPage(arr) {
    if (!arr) return {};
    for (let i = 0; i < arr.length; i++) {
        const v = arr[i];
        if (v && typeof v === 'object' && ('total_pages' in v || 'page_size' in v)) {
            const r = resolve(arr, i);
            if (r && typeof r === 'object') return r;
        }
    }
    return {};
}

/* 列表卡片：从 Nuxt 扁平数组里抠 title/slug/cover */
function extractList(html) {
    const arr = parseNuxtArr(html);
    const items = [];
    const seen = {};
    if (!arr || !arr.length) return { items: items, page: {} };

    for (let i = 0; i < arr.length; i++) {
        const item = arr[i];
        if (!item || typeof item !== 'object' || Array.isArray(item)) continue;
        if (!('title' in item)) continue;
        // 列表页用 detail_route，搜索页用 route；两者可能都没有，靠 slug 兜底
        if (!('slug' in item) && !('detail_route' in item) && !('route' in item)) continue;

        let title = nuxtVal(arr, item.title);
        if (!title || typeof title !== 'string') continue;
        title = t(title);
        if (!title) continue;

        let path = nuxtVal(arr, item.detail_route);
        if (!path || typeof path !== 'string') path = nuxtVal(arr, item.route);
        if (!path || typeof path !== 'string') {
            const slug = nuxtVal(arr, item.slug);
            if (slug && typeof slug === 'string') path = '/drama/' + slug;
        }
        if (!path || typeof path !== 'string') continue;
        path = t(path);
        if (seen[path]) continue;
        seen[path] = 1;

        let pic = '';
        const cover = nuxtVal(arr, item.cover);
        if (typeof cover === 'string') {
            pic = cover;                       // 搜索页：索引直接指向 URL 字符串
        } else if (cover && typeof cover === 'object') {
            const raw = nuxtVal(arr, cover.url);
            if (raw && typeof raw === 'string') pic = raw;
        }
        if (!pic) {
            for (const k of ['cover_url', 'image', 'pic', 'poster']) {
                const v = nuxtVal(arr, item[k]);
                if (typeof v === 'string' && /^https?:|^\/\//.test(v)) { pic = v; break; }
                if (v && typeof v === 'object') {
                    const u = nuxtVal(arr, v.url);
                    if (typeof u === 'string' && /^https?:|^\/\//.test(u)) { pic = u; break; }
                }
            }
        }

        let eps = nuxtVal(arr, item.total_episode_count)
            || nuxtVal(arr, item.published_episode_count)
            || nuxtVal(arr, item.latest_episode_number);
        if (typeof eps === 'object') eps = '';

        // id 里带 path/title/pic，detail 时无需再抓列表页
        const vid = 'cg:' + encodeURIComponent(path)
            + '||' + encodeURIComponent(title)
            + '||' + encodeURIComponent(pic || '');
        items.push({
            vod_id: vid,
            vod_name: title,
            vod_pic: proxyImg(pic),
            vod_remarks: eps ? '全' + eps + '集' : ''
        });
    }
    return { items: items, page: findPage(arr) };
}

function toVideos(html) { return extractList(html).items; }

/* ---------------- 页面 URL ---------------- */

/* 实测（2026-12-01）：只有 /browse 有 /page-N 路由；
 * 原创/魔改/漫剧/真人/AI 等栏目 Nuxt 的 next_route 为 null（只有一页），
 * 且 /page-2 一律 404。首页 / 也没有 /page-N。 */
function pageUrl(tid, pg) {
    pg = parseInt(pg, 10) || 1;
    if (pg > 1 && tid !== 'browse') return '';   // 不支持翻页，调用方按空页处理
    const base = (!tid || tid === 'home') ? '' : '/' + tid;
    return SITE_URL + (base || '/');
}

/* ---------------- 播放地址 ---------------- */

function m3u8InTree(arr) {
    if (!arr || !arr.length) return '';
    const seen = {};
    const stack = [0];
    let depth = 0;
    while (stack.length && depth++ < 200000) {
        const i = stack.pop();
        if (typeof i !== 'number' || i < 0 || i >= arr.length || seen[i]) continue;
        seen[i] = 1;
        const v = arr[i];
        if (v && typeof v === 'object' && !Array.isArray(v)) {
            for (const key of ['source_url', 'h265_url', 'play_url', 'url']) {
                const raw = v[key];
                const u = typeof raw === 'string' ? deEsc(raw) : deEsc(nuxtVal(arr, raw));
                if (u.indexOf('http') === 0 && u.indexOf('.m3u8') >= 0) return u;
            }
            Object.keys(v).forEach(function (k) {
                if (typeof v[k] === 'number') stack.push(v[k]);
            });
        } else if (Array.isArray(v)) {
            v.forEach(function (x) { if (typeof x === 'number') stack.push(x); });
        }
    }
    return '';
}

function pickM3u8(html) {
    const arr = parseNuxtArr(html);
    let u = m3u8InTree(arr);
    if (u) return u;

    const raw = arr ? deEsc(JSON.stringify(arr)) : '';
    const pats = [
        /https?:\/\/[^\s"'<>\\]+?\.m3u8[^\s"'<>\\]*/i,
        /https?:\\?\/\\?\/[^\s"'<>]+?\.m3u8[^\s"'<>]*/i
    ];
    for (const p of pats) {
        const m = raw.match(p) || String(html || '').match(p);
        if (m) return deEsc(m[0]);
    }
    const og = String(html).match(/property="og:video(?::secure_url)?"\s+content="([^"]+\.m3u8)"/i);
    if (og) return deEsc(og[1]);
    const vd = String(html).match(/<video[^>]*src="([^"]+\.m3u8)"/i);
    if (vd) return deEsc(vd[1]);
    return '';
}

async function resolvePlay(path) {
    const html = await fetchHtml(absUrl(path));
    if (!html || html.length < 200) return '';
    return pickM3u8(html);
}

/* ---------------- detail id：兼容 cg: 与 drama_ ---------------- */

function parseVodId(id) {
    const raw = String(id || '').trim();
    let path = '', title = '', pic = '';
    const s = raw.replace(/^cg:/, '');
    const parts = s.split('||');
    if (parts.length) {
        try { path = decodeURIComponent(parts[0]); }
        catch (e) { path = parts[0]; }
    }
    if (parts.length >= 2) {
        try { title = decodeURIComponent(parts[1]); } catch (e) { title = parts[1]; }
    }
    if (parts.length >= 3) {
        try { pic = decodeURIComponent(parts[2]); } catch (e) { pic = parts[2]; }
    }
    // py 源格式：drama_<slug> 或裸 slug（无斜杠才算裸 slug）
    if (/^drama_/.test(path) || (/^dj-/.test(path) && path.indexOf('/') === -1)) {
        const slug = path.replace(/^drama_/, '');
        path = '/drama/' + slug;
    }
    if (path && path.charAt(0) !== '/') path = '/' + path;
    return { path: path, title: title, pic: pic };
}

/* ---------------- 标准接口 ---------------- */

async function init(cfg) {
    cfg = cfg || {};
    let ext = cfg.ext;
    if (ext && typeof ext === 'object') ext = ext.url || ext.host || ext.site || '';
    if (ext && typeof ext === 'string' && ext.trim()) {
        SITE_URL = ext.trim().replace(/\/+$/, '');
    } else {
        SITE_URL = SITE;
    }
    PAGE_CACHE = {};
    return;
}

async function home(filter) {
    return JSON.stringify({
        class: [
            { type_name: '推荐', type_id: 'home' },
            { type_name: '原创短剧', type_id: 'yuanchuang' },
            { type_name: '魔改短剧', type_id: 'mogai' },
            { type_name: 'AI漫剧', type_id: 'manju' },
            { type_name: '真人短剧', type_id: 'zhenren' },
            { type_name: 'AI短剧', type_id: 'aiduanju' },
            { type_name: '片库索引', type_id: 'browse' }
        ]
    });
}

async function homeVideoContent() {
    try {
        const html = await fetchHtml(SITE_URL + '/');
        return JSON.stringify({ list: toVideos(html) });
    } catch (e) {
        return JSON.stringify({ list: [] });
    }
}

async function category(tid, pg, filter, ext) {
    pg = parseInt(pg, 10) || 1;
    try {
        const url = pageUrl(tid, pg);
        if (!url) {
            return JSON.stringify({ list: [], page: pg, pagecount: pg - 1, limit: 30, total: 0 });
        }
        const html = await fetchHtml(url);
        let data = extractList(html);
        let videos = data.items;

        // 分类页第一页空时回退首页一次
        if (!videos.length && pg === 1 && tid && tid !== 'home') {
            data = extractList(await fetchHtml(SITE_URL + '/'));
            videos = data.items;
        }

        const page = data.page || {};
        // Nuxt 的 total_pages / page_size / total 都是索引引用（resolve 后才是真值），
        // 且实测非 browse 栏目的值不可信；统一用「本页条数」决定能否翻页。
        let pages = 1;
        if (tid === 'browse') {
            pages = videos.length ? Math.max(pg + 1, 40) : Math.max(pg - 1, 1);
        }

        return JSON.stringify({
            list: videos,
            page: pg,
            pagecount: pages,
            limit: 30,
            total: videos.length
        });
    } catch (e) {
        return JSON.stringify({ list: [], page: pg, pagecount: 1, limit: 30, total: 0 });
    }
}

async function detail(id) {
    try {
        const p = parseVodId(id);
        if (!p.path) return JSON.stringify({ list: [] });
        const html = await fetchHtml(absUrl(p.path));
        if (!html || html.length < 200) return JSON.stringify({ list: [] });

        const arr = parseNuxtArr(html);
        const slug = p.path.replace(/\/+$/, '').split('/').pop();
        let title = p.title || '';
        let pic = p.pic || '';
        let cnt = 0;

        if (arr && arr.length) {
            for (let i = 0; i < arr.length; i++) {
                const it = arr[i];
                if (!it || typeof it !== 'object' || Array.isArray(it)) continue;
                if (it.slug !== undefined && !title) {
                    const v = nuxtVal(arr, it.slug);
                    if (v === slug) {
                        const tv = nuxtVal(arr, it.title);
                        if (typeof tv === 'string' && tv.trim()) title = tv.trim();
                        const cov = nuxtVal(arr, it.cover);
                        if (cov && typeof cov === 'object') {
                            const u = nuxtVal(arr, cov.url);
                            if (typeof u === 'string' && u) pic = u;
                        }
                    }
                }
                // 只认当前剧自己的集数；Nuxt 里还混着「相关推荐」的其它剧
                const itSlug = nuxtVal(arr, it.slug);
                if (itSlug === slug) {
                    for (const k of ['published_episode_count', 'total_episode_count', 'latest_episode_number']) {
                        if (k in it) {
                            const v = nuxtVal(arr, it[k]);
                            if (typeof v === 'number' && v > cnt) cnt = v;
                        }
                    }
                }
            }
        }

        if (!title) {
            const tm = html.match(/<title>([^<]+)<\/title>/i);
            if (tm) title = t(tm[1].split('-')[0]).replace(/在线观看/g, '').trim();
        }
        if (!title) title = slug;

        // 详情页真图优先，失败回退列表封面
        const wlw = html.match(/["'](https?:\/\/[^"']*wlwvch\.cn[^"']+)["']/i);
        if (wlw && !isBadPic(wlw[1])) pic = wlw[1];
        if (isBadPic(pic)) {
            const og = html.match(/property="og:image"\s+content="([^"]+)"/i);
            if (og && !isBadPic(og[1])) pic = og[1];
        }
        if (isBadPic(pic) && arr) {
            for (let i = 0; i < arr.length; i++) {
                const v = arr[i];
                if (typeof v === 'string' && /^https?:/.test(v) && /\.(jpg|jpeg|png|webp)/i.test(v) && !isBadPic(v)) {
                    pic = v; break;
                }
            }
        }

        // 选集：优先 /play/ 链接，其次总集数
        let nums = [];
        const links = html.match(/href=["'](\/play\/[^"']+)["']/gi) || [];
        const seen = {};
        links.forEach(function (h) {
            const m = h.match(/href=["'](\/play\/[^"']+)["']/i);
            if (!m) return;
            const last = m[1].split('/').pop();
            if (/^\d+$/.test(last) && !seen[last]) {
                seen[last] = 1;
                nums.push(parseInt(last, 10));
            }
        });
        nums.sort(function (a, b) { return a - b; });
        // 实测：详情页 HTML 里混有跳号链接（1..26 之外还有 35/36/48），
        // 对应页面只有 151B（不存在）；Nuxt 里当前剧 total_episode_count=26。
        // 只保留从 1 开始的连续集，跳号一律丢弃。
        if (nums.length) {
            const continuous = [];
            for (let n = 1; n <= nums.length; n++) {
                if (nums[n - 1] !== n) break;
                continuous.push(n);
            }
            if (continuous.length) nums = continuous;
        }
        if (!nums.length && cnt > 0) {
            for (let n = 1; n <= Math.min(cnt, 500); n++) nums.push(n);
        }

        const eps = nums.map(function (n) {
            return '第' + n + '集$ep_' + slug + '_' + n;
        });
        const realCnt = nums.length ? nums[nums.length - 1] : 0;

        const video = {
            vod_id: 'drama_' + slug,
            vod_name: title,
            vod_pic: proxyImg(pic),
            vod_play_from: PLAY_FROM,
            vod_play_url: eps.join('#'),
            vod_remarks: realCnt ? '更新至' + realCnt + '集' : ''
        };
        return JSON.stringify({ list: [video] });
    } catch (e) {
        return JSON.stringify({ list: [] });
    }
}

async function search(key, quick, pg) {
    pg = parseInt(pg, 10) || 1;
    try {
        const kw = encodeURIComponent(String(key || '').trim());
        if (!kw) return JSON.stringify({ list: [] });
        const urls = [
            SITE_URL + '/search?keyword=' + kw + (pg > 1 ? '&page=' + pg : ''),
            SITE_URL + '/search/' + kw + (pg > 1 ? '/page-' + pg : '')
        ];
        for (const u of urls) {
            const html = await fetchHtml(u);
            const videos = toVideos(html);
            if (videos.length) {
                return JSON.stringify({ list: videos, page: pg, pagecount: 1, limit: videos.length, total: videos.length });
            }
        }
    } catch (e) { /* 空结果 */ }
    return JSON.stringify({ list: [], page: pg, pagecount: 1, limit: 30, total: 0 });
}

async function play(flag, id, flags) {
    const header = {
        'User-Agent': UA,
        'Referer': SITE_URL + '/',
        'Origin': SITE_URL
    };
    try {
        const raw = String(id || '').trim();
        if (/^https?:\/\//i.test(raw)) {
            return JSON.stringify({ parse: 0, url: deEsc(raw), header: header });
        }
        const m = raw.match(/ep_(.+)_(\d+)$/);
        if (!m) return JSON.stringify({ parse: 0, url: '', header: header });
        const slug = m[1], num = m[2];
        const url = await resolvePlay('/play/' + slug + '/' + num);
        return JSON.stringify({ parse: 0, url: url, header: header });
    } catch (e) {
        return JSON.stringify({ parse: 0, url: '', header: header });
    }
}

export function __jsEvalReturn() {
    return {
        init: init,
        home: home,
        homeVideoContent: homeVideoContent,
        category: category,
        detail: detail,
        search: search,
        play: play
    };
}
