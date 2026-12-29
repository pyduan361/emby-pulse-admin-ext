/* ==========================================================================
   EP Soft Nav —— 站内软导航（类 PJAX）
   --------------------------------------------------------------------------
   背景：面板原本是「每页一份完整 HTML」的 Jinja 多页应用。手机上点底栏/侧栏
   都是整页跳转：旧文档被清空 → 等新 HTML 返回 → 解析、加载样式 → 页面脚本
   再拉数据。中间会露出 0.3~0.8s 的空白纸底，底栏也跟着消失/闪一下（用户反馈
   的「爆闪」「底栏还是有问题」）。跨文档 View Transition 只能遮住一部分，
   还会把新旧底栏叠成两帧。

   做法：
   1. 拦截站内 <a> 点击，fetch 新页面 HTML，用 DOMParser 解析后只替换
      <main>、页面级 <head> 资源（layout 的 block head）与 block scripts；
      侧栏 / 顶栏 / 底栏 / 弹层这些外壳原封不动，底栏只同步选中态与墨滴动画；
   2. 预取：hover / 触摸按下时预取目标页；每次切页后空闲时按顺序预取底栏入口。
      命中缓存时切换同步完成，不等待网络；
   3. 页面脚本生命周期：内联脚本用块作用域包一层（避免再次进入同一页面时
      let/const 重复声明；非严格模式下块内 function 声明仍会提升到全局，
      onclick="fn()" 照常可用）；软导航时 DOMContentLoaded / alpine:init 改为
      立即排队执行；页面注册的 interval / timeout / window|document 监听在离开
      时统一清理；
   4. 任何异常（响应不是布局页、会话失效被重定向、解析失败、fetch 失败）都回退
      为整页跳转，保证功能不回退。
   ========================================================================== */
(function () {
    'use strict';

    if (window.__EP_SOFT_NAV__) return;
    if (!window.fetch || !window.DOMParser || !window.history || !window.Promise || !window.URL) return;
    window.__EP_SOFT_NAV__ = true;

    /* ---------- 原生 API 快照（自身逻辑一律走原生，避免被自己追踪） ---------- */
    var nativeSetInterval = window.setInterval;
    var nativeClearInterval = window.clearInterval;
    var nativeSetTimeout = window.setTimeout;
    var nativeClearTimeout = window.clearTimeout;
    var nativeWinAdd = window.addEventListener;
    var nativeWinRemove = window.removeEventListener;
    var nativeDocAdd = document.addEventListener;
    var nativeDocRemove = document.removeEventListener;
    var nativeFetch = window.fetch.bind(window);

    /* layout 自己的脚本在 core 作用域内执行（window.__epCore === true），
       页面内容 / 页面脚本在页面作用域内执行（false）。只有页面作用域里注册的
       定时器与全局监听会被记下来，离开页面时统一清理。 */
    window.__epCore = true;

    var trackedIntervals = [];
    var trackedTimeouts = [];
    var trackedListeners = [];
    var trackedFetches = [];
    var pageToken = 0;

    window.setInterval = function (fn, ms) {
        var id = nativeSetInterval.apply(window, arguments);
        if (window.__epCore === false) trackedIntervals.push(id);
        return id;
    };
    window.setTimeout = function (fn, ms) {
        var id = nativeSetTimeout.apply(window, arguments);
        if (window.__epCore === false) trackedTimeouts.push(id);
        return id;
    };

    // 页面作用域内的 fetch：离页时中止未完成的请求，并让对应的 Promise 永久挂起，
    // 避免旧页的 await 续体（尤其是 catch 里写 DOM 的代码）在新页面上执行/报错。
    window.fetch = function (input, init) {
        if (window.__epCore !== false || typeof window.AbortController !== 'function') {
            return nativeFetch(input, init);
        }
        var rec = { stale: false, ac: null };
        var opts = init;
        try {
            if (!(init && init.signal)) {
                rec.ac = new window.AbortController();
                opts = {};
                if (init) for (var k in init) { if (Object.prototype.hasOwnProperty.call(init, k)) opts[k] = init[k]; }
                if (opts.credentials === undefined) opts.credentials = 'same-origin';
                opts.signal = rec.ac.signal;
            }
        } catch (e) { return nativeFetch(input, init); }
        trackedFetches.push(rec);
        var p;
        try { p = nativeFetch(input, opts); } catch (e) { return Promise.reject(e); }
        return new Promise(function (resolve, reject) {
            p.then(function (v) {
                if (rec.stale) return;
                // 连 res.json()/text() 也做 stale 拦截，覆盖 await (await fetch()).json() 这类写法
                resolve(guardResponse(v, rec));
            }, function (e) { if (rec.stale) return; reject(e); });
        });
    };

    function guardResponse(res, rec) {
        if (!res || typeof res !== 'object' || typeof window.Proxy !== 'function') return res;
        try {
            return new window.Proxy(res, {
                get: function (target, prop) {
                    var val = target[prop];
                    if (typeof val !== 'function') return val;
                    if (prop === 'json' || prop === 'text' || prop === 'blob' || prop === 'arrayBuffer' || prop === 'formData') {
                        return function () {
                            var q = val.apply(target, arguments);
                            return new Promise(function (resolve, reject) {
                                q.then(function (x) { if (rec.stale) return; resolve(x); },
                                       function (e) { if (rec.stale) return; reject(e); });
                            });
                        };
                    }
                    return val.bind(target);
                }
            });
        } catch (e) { return res; }
    }

    function deferPageInit(type, fn) {
        // 软导航时 DOMContentLoaded 不会再来一次；alpine:init 在 Alpine 已加载后也不会再派发。
        // 把回调排到当前脚本跑完之后（宏任务）执行，语义与首次加载一致。
        var tk = pageToken;
        nativeSetTimeout(function () {
            if (tk !== pageToken) return; // 期间已切到别的页面，旧页的初始化丢弃
            try {
                fn.call(document, new Event(type));
            } catch (e) {
                if (window.console && console.error) console.error('[soft-nav] page init failed:', e);
            }
        }, 0);
    }

    function patchAdd(target, origAdd) {
        return function (type, fn, opts) {
            if (window.__epCore === false && typeof fn === 'function') {
                // 注意用实时 readyState：本脚本在 <head> 同步执行时还是 loading，
                // 不能缓存成快照，否则首次加载之后所有切换都会误判为「未就绪」
                if (document.readyState !== 'loading' && (type === 'DOMContentLoaded' || (type === 'alpine:init' && window.Alpine))) {
                    deferPageInit(type, fn);
                    return;
                }
                trackedListeners.push({ target: target, type: type, fn: fn, opts: opts });
            }
            return origAdd.call(target, type, fn, opts);
        };
    }
    window.addEventListener = patchAdd(window, nativeWinAdd);
    document.addEventListener = patchAdd(document, nativeDocAdd);

    // 首次加载：等布局脚本的 DOMContentLoaded 回调都跑完，再常驻页面作用域，
    // 这样之后由用户操作触发的布局定时器（如运行日志轮询）也会随页面切换被清掉。
    nativeDocAdd.call(document, 'DOMContentLoaded', function () {
        nativeSetTimeout(function () { window.__epCore = false; }, 0);
    });

    function cleanupPageScope() {
        var i;
        for (i = 0; i < trackedIntervals.length; i++) {
            try { nativeClearInterval(trackedIntervals[i]); } catch (e) {}
        }
        for (i = 0; i < trackedTimeouts.length; i++) {
            try { nativeClearTimeout(trackedTimeouts[i]); } catch (e) {}
        }
        for (i = 0; i < trackedListeners.length; i++) {
            var l = trackedListeners[i];
            try {
                if (l.target === window) nativeWinRemove.call(window, l.type, l.fn, l.opts);
                else nativeDocRemove.call(document, l.type, l.fn, l.opts);
            } catch (e) {}
        }
        for (i = 0; i < trackedFetches.length; i++) {
            var r = trackedFetches[i];
            r.stale = true;
            try { if (r.ac) r.ac.abort(); } catch (e) {}
        }
        trackedIntervals = [];
        trackedTimeouts = [];
        trackedListeners = [];
        trackedFetches = [];
    }

    /* ---------- 链接判定 ---------- */
    var SKIP_PATHS = ['/login', '/logout', '/register', '/ui'];
    var SKIP_PREFIX = ['/api/', '/static/', '/ui/'];
    var FILE_RE = /\.(png|jpe?g|gif|webp|svg|ico|bmp|pdf|csv|xlsx?|docx?|zip|rar|7z|tar|gz|mp4|mkv|mp3|json|txt|xml|apk)$/i;

    function internalUrl(raw) {
        if (!raw) return null;
        var u;
        try { u = new URL(raw, location.href); } catch (e) { return null; }
        if (u.origin !== location.origin) return null;
        if (u.protocol !== 'http:' && u.protocol !== 'https:') return null;
        var p = u.pathname;
        var i;
        for (i = 0; i < SKIP_PREFIX.length; i++) {
            if (p.indexOf(SKIP_PREFIX[i]) === 0) return null;
        }
        for (i = 0; i < SKIP_PATHS.length; i++) {
            if (p === SKIP_PATHS[i] || p.indexOf(SKIP_PATHS[i] + '/') === 0) return null;
        }
        if (FILE_RE.test(p)) return null;
        return u;
    }

    function keyOfUrl(u) { return u.pathname + u.search; }

    /* ---------- 抓取与缓存 ---------- */
    var cache = {};     // key -> { html, ts }
    var inflight = {};  // key -> Promise
    var TTL = 15000;    // 15s 内的缓存直接复用；更久则重新拉取（旧页面保持可见）

    function fetchPage(key) {
        if (inflight[key]) return inflight[key];
        // 超时兜底：8 秒还没拿到就主动中止并清掉 inflight，避免这次点击（或被它占住的
        // 同 key 后续点击）永远等不到结果，界面像「点了没反应」。中止后调用方走整页跳转。
        var ac = (typeof AbortController === 'function') ? new AbortController() : null;
        var timeoutId = null;
        var timedOut = false;
        if (ac) {
            timeoutId = nativeSetTimeout(function () {
                timedOut = true;
                try { ac.abort(); } catch (e) {}
            }, 8000);
        }
        var init = {
            credentials: 'same-origin',
            cache: 'no-store',
            headers: { 'X-EP-Soft-Nav': '1', 'Accept': 'text/html' }
        };
        if (ac) init.signal = ac.signal;
        var raw = nativeFetch(key, init).then(function (res) {
            if (!res.ok || res.redirected) throw new Error('bad response');
            var ct = res.headers.get('content-type') || '';
            if (ct.indexOf('text/html') < 0) throw new Error('not html');
            return res.text();
        }).then(function (html) {
            cache[key] = { html: html, ts: Date.now() };
            return html;
        });
        var finish = function () {
            if (timeoutId) { nativeClearTimeout(timeoutId); timeoutId = null; }
            delete inflight[key];
        };
        raw.then(finish, finish);
        var guarded = raw.catch(function (e) { throw (timedOut ? new Error('timeout') : e); });
        inflight[key] = guarded;
        // 调用方（navigate / prefetch）都自带 rejection 处理，这里再兜一层避免未处理异常
        guarded.catch(function () {});
        return guarded;
    }

    function prefetch(key) {
        if (!key) return;
        var c = cache[key];
        if (c && Date.now() - c.ts < TTL) return;
        if (inflight[key]) return;
        fetchPage(key).catch(function () {});
    }

    /* ---------- 顶部进度条（只用于未命中缓存的切换，延迟 120ms 再出现） ---------- */
    var bar = null;
    var barTimer = null;
    var barOn = false;
    function showProgress() {
        if (barOn) return;
        barOn = true;
        if (!bar) {
            bar = document.createElement('div');
            bar.id = 'ep-softnav-bar';
            bar.style.cssText = 'position:fixed;top:0;left:0;height:2px;width:0;opacity:0;z-index:2147483000;' +
                'background:linear-gradient(90deg,#7fa96b,#c9a227);pointer-events:none;' +
                'transition:width .22s ease,opacity .25s ease;box-shadow:0 0 8px rgba(201,162,39,.45);';
            (document.body || document.documentElement).appendChild(bar);
        }
        barTimer = nativeSetTimeout(function () {
            barTimer = null;
            if (!barOn || !bar) return;
            bar.style.opacity = '1';
            bar.style.width = '62%';
            nativeSetTimeout(function () { if (barOn && bar) bar.style.width = '88%'; }, 320);
        }, 120);
    }
    function hideProgress() {
        if (!barOn) return;
        barOn = false;
        if (barTimer) { nativeClearTimeout(barTimer); barTimer = null; }
        if (!bar) return;
        bar.style.width = '100%';
        nativeSetTimeout(function () {
            if (barOn || !bar) return;
            bar.style.opacity = '0';
            nativeSetTimeout(function () { if (!barOn && bar) bar.style.width = '0'; }, 280);
        }, 120);
    }

    /* ---------- DOM 工具 ---------- */
    function findComment(root, value) {
        if (!root) return null;
        var kids = root.childNodes;
        for (var i = 0; i < kids.length; i++) {
            var n = kids[i];
            if (n.nodeType === 8 && (n.nodeValue || '').trim() === value) return n;
        }
        return null;
    }

    // 取某容器内两个注释标记之间的直接子节点
    function regionNodes(root, begin, end) {
        var out = [];
        var container = root;
        if (!container) return out;
        var n = container.firstChild;
        var inside = false;
        while (n) {
            var next = n.nextSibling;
            if (n.nodeType === 8) {
                var v = (n.nodeValue || '').trim();
                if (v === begin) { inside = true; n = next; continue; }
                if (v === end) { inside = false; n = next; continue; }
            }
            if (inside) out.push(n);
            n = next;
        }
        return out;
    }

    function closestEl(el, sel) {
        while (el && el.nodeType === 1) {
            if (el.matches ? el.matches(sel) : (el.msMatchesSelector && el.msMatchesSelector(sel))) return el;
            el = el.parentNode;
        }
        return null;
    }

    function scroller() {
        var m = document.querySelector('main[data-page]');
        return m ? m.parentElement : null;
    }

    /* ---------- 外壳状态同步 ---------- */
    function closeOverlays() {
        try {
            var sheet = document.getElementById('bottom-sheet');
            if (sheet && !sheet.classList.contains('translate-y-full') && typeof window.toggleBottomSheet === 'function') {
                window.toggleBottomSheet();
            }
        } catch (e) {}
        try {
            var sm = document.getElementById('ep-global-search');
            if (sm && !sm.classList.contains('hidden') && typeof window.closeGlobalSearch === 'function') window.closeGlobalSearch();
        } catch (e) {}
        try {
            var h1 = document.getElementById('notify-history-modal');
            if (h1 && !h1.classList.contains('hidden') && typeof window.closeHistoryModal === 'function') window.closeHistoryModal();
        } catch (e) {}
        try {
            var h2 = document.getElementById('notify-mute-modal');
            if (h2 && !h2.classList.contains('hidden') && typeof window.closeNotifyMuteModal === 'function') window.closeNotifyMuteModal();
        } catch (e) {}
        try {
            var h3 = document.getElementById('network-check-modal');
            if (h3 && !h3.classList.contains('hidden') && typeof window.closeNetworkCheckModal === 'function') window.closeNetworkCheckModal();
        } catch (e) {}
        try {
            var h4 = document.getElementById('sys-log-modal');
            if (h4 && !h4.classList.contains('hidden') && typeof window.closeLogModal === 'function') window.closeLogModal();
        } catch (e) {}
        // 顶栏下拉（通知 / 快捷工具 / 热播）：派发一次外部点击让布局自己的处理器收起
        try { document.body.dispatchEvent(new MouseEvent('click', { bubbles: true })); } catch (e) {}
    }

    // 把新文档 head 里 block head 区域的资源搬到当前文档；返回其中的 <script>（交给按序执行器）
    function syncHead(doc) {
        var live = regionNodes(document.head, 'ep-head-begin', 'ep-head-end');
        for (var i = 0; i < live.length; i++) {
            if (live[i].parentNode) live[i].parentNode.removeChild(live[i]);
        }
        var out = [];
        var nodes = regionNodes(doc.head, 'ep-head-begin', 'ep-head-end');
        var endMark = findComment(document.head, 'ep-head-end');
        for (i = 0; i < nodes.length; i++) {
            var n = nodes[i];
            if (n.nodeType !== 1) continue;
            if (n.tagName === 'SCRIPT') {
                out.push(n.cloneNode(true));
                continue;
            }
            var clone = n.cloneNode(true);
            if (endMark && endMark.parentNode) endMark.parentNode.insertBefore(clone, endMark);
            else document.head.appendChild(clone);
        }
        return out;
    }

    // 取新文档 block scripts 区域的内容：脚本交给按序执行器，其余节点替换当前文档对应区域
    function syncBlockScripts(doc) {
        var out = [];
        var live = regionNodes(document.body, 'ep-scripts-begin', 'ep-scripts-end');
        for (var i = 0; i < live.length; i++) {
            if (live[i].parentNode) live[i].parentNode.removeChild(live[i]);
        }
        var nodes = regionNodes(doc.body, 'ep-scripts-begin', 'ep-scripts-end');
        var endMark = findComment(document.body, 'ep-scripts-end');
        for (i = 0; i < nodes.length; i++) {
            var n = nodes[i];
            if (n.nodeType !== 1) continue;
            var clone = n.cloneNode(true);
            if (endMark && endMark.parentNode) endMark.parentNode.insertBefore(clone, endMark);
            else document.body.appendChild(clone);
            if (n.tagName === 'SCRIPT') out.push(n.cloneNode(true));
        }
        return out;
    }

    function syncChrome(doc, url) {
        var i, list, h;
        // 侧栏导航选中态
        var map = {};
        list = doc.querySelectorAll('a.p-side-link');
        for (i = 0; i < list.length; i++) map[list[i].getAttribute('href')] = list[i].classList.contains('active');
        list = document.querySelectorAll('a.p-side-link');
        for (i = 0; i < list.length; i++) {
            h = list[i].getAttribute('href');
            if (Object.prototype.hasOwnProperty.call(map, h)) list[i].classList.toggle('active', !!map[h]);
        }
        // 个人中心入口高亮
        var npu = doc.querySelector('.p-user'), cpu = document.querySelector('.p-user');
        if (npu && cpu) cpu.classList.toggle('is-current', npu.classList.contains('is-current'));
        // 面包屑
        var nc = doc.querySelector('.p-crumb-cur'), cc = document.querySelector('.p-crumb-cur');
        if (nc && cc) cc.textContent = nc.textContent;
        // 底栏选中态 + 墨滴动画
        if (window.EPMobileDock && typeof window.EPMobileDock.syncActive === 'function') {
            try { window.EPMobileDock.syncActive(url); } catch (e) {}
        }
    }

    /* ---------- 页面脚本按序执行 ---------- */
    var loadedScripts = {};
    var alpineStartPending = null;
    var alpineQMOrig = null;

    function abortPendingAlpine() {
        alpineStartPending = null;
        if (alpineQMOrig) {
            try { window.queueMicrotask = alpineQMOrig; } catch (e) {}
            alpineQMOrig = null;
        }
    }

    function runScripts(list, done, token) {
        var idx = 0;
        function next() {
            // 本次切换已被新的切换取代：丢弃剩余脚本，避免旧页脚本在新页 DOM 上执行
            if (token !== pageToken) return;
            if (idx >= list.length) { done(); return; }
            var s = list[idx++];
            var src = s.getAttribute('src');
            if (src) {
                var abs;
                try { abs = new URL(src, location.href).href; } catch (e) { next(); return; }
                if (loadedScripts[abs]) { next(); return; }
                loadedScripts[abs] = true;
                var el = document.createElement('script');
                for (var a = 0; a < s.attributes.length; a++) {
                    var at = s.attributes[a];
                    if (at.name === 'defer' || at.name === 'async') continue;
                    el.setAttribute(at.name, at.value);
                }
                // Alpine 的 CDN 构建在脚本末尾用 queueMicrotask 自动 start()：
                // 首次通过软导航加载时先截住这次 start，等页面脚本把 Alpine.data 注册完再启动
                var isAlpine = /(^|\/)alpine(\.min)?\.js(\?|$)/i.test(abs);
                var origQM = null;
                if (isAlpine && !window.Alpine && typeof window.queueMicrotask === 'function') {
                    origQM = window.queueMicrotask;
                    alpineQMOrig = origQM;
                    window.queueMicrotask = function (fn) { alpineStartPending = fn; };
                }
                el.onload = el.onerror = function () {
                    if (origQM) { try { window.queueMicrotask = origQM; } catch (e) {} alpineQMOrig = null; }
                    el.onload = el.onerror = null;
                    nativeSetTimeout(next, 0);
                };
                document.head.appendChild(el);
                return;
            }
            var type = (s.getAttribute('type') || '').toLowerCase();
            if (type && type.indexOf('javascript') < 0 && type !== 'module') { next(); return; }
            var code = s.textContent || '';
            if (code.replace(/\s+/g, '')) {
                var sc = document.createElement('script');
                if (type === 'module') sc.type = 'module';
                // 块作用域：let/const/class 留在块内，二次进入同一页面不会重复声明报错；
                // 非严格模式下块内 function 声明仍提升到全局（Annex B），onclick 可正常调用
                sc.textContent = '{\n' + code + '\n}';
                (document.body || document.documentElement).appendChild(sc);
                if (sc.parentNode) sc.parentNode.removeChild(sc);
            }
            next();
        }
        next();
    }

    /* ---------- 应用新文档 ---------- */
    var navSeq = 0;

    function applyHtml(html, url, opts) {
        opts = opts || {};
        var doc;
        try { doc = new DOMParser().parseFromString(html, 'text/html'); } catch (e) { return false; }
        var newMain = doc.querySelector('main[data-page]');
        var oldMain = document.querySelector('main[data-page]');
        if (!newMain || !oldMain) return false;

        var token = ++pageToken;
        abortPendingAlpine();
        closeOverlays();
        cleanupPageScope();

        // Alpine：旧子树交给 destroyTree 统一销毁（x-effect / x-if 都能收尾）；
        // 销毁与替换内容这两步要让 Alpine 自己的 MutationObserver 跳过，
        // 否则它会再自动初始化一次新内容，叠加下面手动 initTree 造成指令登记两次，
        // 离开页面时 x-for 清理器二次执行读已删除的 _x_lookup 而抛 TypeError。
        if (window.Alpine && typeof window.Alpine.destroyTree === 'function') {
            try { window.Alpine.destroyTree(oldMain); } catch (e) {}
        }
        oldMain._x_ignoreMutationObserver = true;

        // 页面级 head 资源 + 脚本（block head → main 内联 → block scripts，与原文档顺序一致）
        var scripts = syncHead(doc);

        var ms = newMain.querySelectorAll('script');
        var i;
        for (i = 0; i < ms.length; i++) scripts.push(ms[i].cloneNode(true));
        for (i = 0; i < ms.length; i++) { if (ms[i].parentNode) ms[i].parentNode.removeChild(ms[i]); }

        var blockScripts = syncBlockScripts(doc);
        for (i = 0; i < blockScripts.length; i++) scripts.push(blockScripts[i]);

        // 替换主内容（脚本节点已摘除，避免留下惰性副本）
        oldMain.setAttribute('data-page', newMain.getAttribute('data-page') || '');
        oldMain.innerHTML = newMain.innerHTML;

        // 外壳状态
        if (doc.body && doc.body.className !== document.body.className) {
            document.body.className = doc.body.className;
        }
        if (doc.title) document.title = doc.title;
        syncChrome(doc, url);

        // 历史记录（先改 URL 再跑脚本：页面脚本可能读 location.search）
        if (opts.push) {
            try { history.pushState({ ep: 1 }, '', url); } catch (e) { location.href = url; return true; }
        }

        var alpineNeeded = !!doc.querySelector('script[src*="alpine"]') || !!oldMain.querySelector('[x-data]');

        window.__epCore = false;
        runScripts(scripts, function () {
            if (token !== pageToken) return;
            // 等本轮 MutationObserver 微任务把跳过的记录消费掉，再撤掉 ignore 标记
            if (alpineStartPending) {
                var st = alpineStartPending;
                alpineStartPending = null;
                // 先让排在前面已 defer 的 alpine:init 回调把 Alpine.data 注册完，再 start
                nativeSetTimeout(function () {
                    try { delete oldMain._x_ignoreMutationObserver; } catch (e) { oldMain._x_ignoreMutationObserver = false; }
                    if (token !== pageToken) return;
                    try { st(); } catch (e) { if (window.console && console.error) console.error('[soft-nav] alpine start:', e); }
                    afterSwap(url, opts);
                }, 0);
                return;
            }
            if (window.Alpine && alpineNeeded) {
                // 等本轮排队的 DOMContentLoaded / alpine:init 回调把组件注册完，再初始化新内容
                nativeSetTimeout(function () {
                    try { delete oldMain._x_ignoreMutationObserver; } catch (e) { oldMain._x_ignoreMutationObserver = false; }
                    if (token !== pageToken) return;
                    try { window.Alpine.initTree(oldMain); } catch (e) {}
                    afterSwap(url, opts);
                }, 0);
                return;
            }
            try { delete oldMain._x_ignoreMutationObserver; } catch (e) { oldMain._x_ignoreMutationObserver = false; }
            afterSwap(url, opts);
        }, token);
        return true;
    }

    function afterSwap(url, opts) {
        var sc = scroller();
        if (sc) {
            var want = (opts && typeof opts.restoreScroll === 'number') ? opts.restoreScroll : 0;
            sc.scrollTop = want;
            if (want > 0) nativeSetTimeout(function () { if (sc.scrollTop !== want) sc.scrollTop = want; }, 60);
        }
        schedulePrefetch();
    }

    function safeApply(html, key, opts) {
        // 解析 / 替换过程中任何异常都退回整页跳转，绝不让一次点击「点了没反应」
        try {
            return !!applyHtml(html, key, opts);
        } catch (e) {
            if (window.console && console.error) console.error('[soft-nav] apply failed:', e);
            return false;
        }
    }

    function navigate(key, opts) {
        opts = opts || {};
        var seq = ++navSeq;
        var c = cache[key];
        if (c && Date.now() - c.ts < TTL) {
            if (safeApply(c.html, key, opts)) return;
            location.href = key;
            return;
        }
        showProgress();
        fetchPage(key).then(function (html) {
            hideProgress();
            if (seq !== navSeq) return;
            if (!safeApply(html, key, opts)) location.href = key;
        }, function () {
            hideProgress();
            if (seq !== navSeq) return;
            location.href = key;
        });
    }

    /* ---------- 点击拦截 ---------- */
    nativeDocAdd.call(document, 'click', function (ev) {
        if (ev.defaultPrevented) return;
        if (ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
        var a = closestEl(ev.target, 'a[href]');
        if (!a) return;
        if (a.target && a.target !== '_self') return;
        if (a.hasAttribute('download')) return;
        if (a.getAttribute('data-no-soft') !== null) return;
        var rel = a.getAttribute('rel') || '';
        if (/\bexternal\b/i.test(rel)) return;
        var raw = a.getAttribute('href');
        if (!raw || raw.charAt(0) === '#') return;
        if (/^(javascript|mailto|tel):/i.test(raw)) return;
        var u = internalUrl(raw);
        if (!u) return;
        // 仅 hash 变化交给浏览器
        if (u.pathname === location.pathname && u.search === location.search && u.hash) return;

        ev.preventDefault();
        if (a.closest && a.closest('#bottom-sheet') && typeof window.toggleBottomSheet === 'function') {
            try { window.toggleBottomSheet(); } catch (e) {}
        }
        var key = keyOfUrl(u);
        var cur = location.pathname + location.search;
        if (key === cur) {
            // 点当前页：回到顶部
            var sc = scroller();
            if (sc) sc.scrollTop = 0;
            return;
        }
        navigate(key, { push: true });
    }, false);

    /* ---------- 预取：hover / 触摸按下立即预取；空闲时预取底栏入口 ---------- */
    function onIntent(ev) {
        var a = closestEl(ev.target, 'a[href]');
        if (!a) return;
        if (a.target && a.target !== '_self') return;
        var u = internalUrl(a.getAttribute('href'));
        if (!u) return;
        var key = keyOfUrl(u);
        if (key === location.pathname + location.search) return;
        prefetch(key);
    }
    nativeDocAdd.call(document, 'pointerdown', onIntent, true);
    nativeDocAdd.call(document, 'touchstart', onIntent, { capture: true, passive: true });
    nativeDocAdd.call(document, 'mouseover', onIntent, true);

    var prefetchTimer = null;
    function schedulePrefetch() {
        if (prefetchTimer) { nativeClearTimeout(prefetchTimer); prefetchTimer = null; }
        prefetchTimer = nativeSetTimeout(function () {
            prefetchTimer = null;
            if (document.hidden) return;
            try {
                var conn = navigator.connection || navigator.mozConnection || navigator.webkitConnection;
                if (conn && (conn.saveData || /(^|-)2g$/.test(conn.effectiveType || ''))) return;
            } catch (e) {}
            var cur = location.pathname + location.search;
            var keys = [];
            var links = document.querySelectorAll('#mobile-dynamic-nav-container a[data-dock-key]');
            for (var i = 0; i < links.length; i++) {
                var u = internalUrl(links[i].getAttribute('href'));
                if (!u) continue;
                var k = keyOfUrl(u);
                if (k !== cur && keys.indexOf(k) < 0) keys.push(k);
            }
            var idx = 0;
            (function step() {
                if (idx >= keys.length) return;
                var k2 = keys[idx++];
                var c = cache[k2];
                if (c && Date.now() - c.ts < TTL) { step(); return; }
                fetchPage(k2).then(function () { nativeSetTimeout(step, 140); }, function () { nativeSetTimeout(step, 140); });
            })();
        }, 900);
    }

    /* ---------- 前进 / 后退 ---------- */
    nativeWinAdd.call(window, 'popstate', function () {
        var key = location.pathname + location.search;
        var want = 0;
        try { if (history.state && typeof history.state.epScroll === 'number') want = history.state.epScroll; } catch (e) {}
        navigate(key, { push: false, restoreScroll: want });
    });

    // 离开当前历史项前记下滚动位置，返回时可恢复
    nativeWinAdd.call(window, 'pagehide', function () { /* 整页离开无需处理 */ });

    nativeWinAdd.call(window, 'load', function () { schedulePrefetch(); });

    // 调试开关
    window.EPSoftNav = {
        navigate: navigate,
        prefetch: prefetch,
        clearCache: function () { cache = {}; },
        isInternal: function (raw) { return !!internalUrl(raw); }
    };
})();
