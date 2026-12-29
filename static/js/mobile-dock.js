/* ==========================================================================
   EPMobileDock —— 移动端自定义底栏
   --------------------------------------------------------------------------
   固定屏幕底部，入口由 NAV_MAP 配置并经「菜单 → 自定义底部导航」保存到
   localStorage 的 ep_mobile_nav（数组，最多 4 个）。支持图标、文字、选中态
   与页面路径同步；底栏的尺寸/安全区/避让在 static/css/mobile-dock.css。
   ========================================================================== */
(function () {
    'use strict';

    const DOCK_KEY = 'ep_mobile_nav';
    const DOCK_MAX = 4;
    const NAV_MAP = {
        'dashboard': { icon: 'fa-chart-line', text: '数据', url: '/' },
        'requests_admin': { icon: 'fa-clapperboard', text: '工单', url: '/requests_admin' },
        'users': { icon: 'fa-users-gear', text: '用户', url: '/users_manage' },
        'details': { icon: 'fa-magnifying-glass-chart', text: '洞察', url: '/details' },
        'insight': { icon: 'fa-chart-pie', text: '全景', url: '/insight' },
        'gaps': { icon: 'fa-puzzle-piece', text: '缺集', url: '/gaps' },
        'dedupe': { icon: 'fa-clone', text: '去重', url: '/dedupe' },
        'content': { icon: 'fa-film', text: '排行', url: '/content' },
        'history': { icon: 'fa-clock-rotate-left', text: '历史', url: '/history' },
        'calendar': { icon: 'fa-calendar-days', text: '日历', url: '/calendar' },
        'bot': { icon: 'fa-robot', text: '机器', url: '/bot' },
        'clients': { icon: 'fa-desktop', text: '管控', url: '/clients' },
        'risk': { icon: 'fa-shield-halved', text: '风控', url: '/risk' },
        'cards': { icon: 'fa-ticket', text: '卡密', url: '/cards' },
        'announce': { icon: 'fa-bullhorn', text: '公告', url: '/announce' },
        'report': { icon: 'fa-wand-magic-sparkles', text: '工坊', url: '/report' },
        'tasks': { icon: 'fa-bolt', text: '任务', url: '/tasks' },
        'settings': { icon: 'fa-gear', text: '设置', url: '/settings' },
        'about': { icon: 'fa-circle-info', text: '关于', url: '/about' },
        'me': { icon: 'fa-house-user', text: '我的', url: '/me' },
        'reqs': { icon: 'fa-clapperboard', text: '求片', url: '/reqs' },
        'rank': { icon: 'fa-chart-line', text: '频率', url: '/rank' },
        'menu': { icon: 'fa-bars', text: '菜单', url: '/menu' },
        'myfreq': { icon: 'fa-wave-square', text: '频率', url: '/myfreq' }
    };
    const MEMBER_KEYS = ['me', 'reqs', 'myfreq', 'menu'];

    function isAdmin() {
        try { return typeof EP_IS_ADMEN !== 'undefined' ? !!EP_IS_ADMEN : false; } catch (e) { return false; }
    }
    function allowedKeys() {
        if (isAdmin()) return Object.keys(NAV_MAP);
        return MEMBER_KEYS.filter(function (k) { return !!NAV_MAP[k]; });
    }
    function defaults() {
        return isAdmin()
            ? ['dashboard', 'requests_admin', 'users', 'settings']
            : ['me', 'reqs', 'myfreq', 'menu'];
    }
    function normalizePath(raw) {
        let p = String(raw || '/');
        if (p.charAt(0) !== '/') p = '/' + p;
        if (p.length > 1 && p.charAt(p.length - 1) === '/') p = p.slice(0, -1);
        return p;
    }
    function currentPath() {
        return normalizePath(window.location.pathname || '/');
    }
    function isActiveItem(item, cur) {
        if (!item) return false;
        if (item.url === '/') return cur === '/';
        return cur === item.url || cur.indexOf(item.url + '/') === 0;
    }
    function readNav() {
        // 会员底栏固定四项（我的 / 求片 / 频率 / 菜单），不再开放自定义
        if (!isAdmin()) return defaults();
        let arr = null;
        try { arr = JSON.parse(localStorage.getItem(DOCK_KEY) || 'null'); } catch (e) { arr = null; }
        if (!Array.isArray(arr)) arr = [];
        const allowed = allowedKeys();
        const seen = {};
        const out = [];
        arr.forEach(function (raw) {
            const k = String(raw || '');
            if (!NAV_MAP[k] || allowed.indexOf(k) < 0 || seen[k]) return;
            seen[k] = true;
            out.push(k);
        });
        if (!out.length) return defaults();
        return out.slice(0, DOCK_MAX);
    }

    let modalBuilt = false;

    function render() {
        const container = document.getElementById('mobile-dynamic-nav-container');
        if (!container) return;
        // 会员端四项导航由模板服务端渲染好（data-ep-dock-ssr="member"）：
        // 首帧底栏已在屏幕上，这里不再重写 innerHTML，避免切页时底栏闪一下/晚出现。
        if (!isAdmin() && container.dataset.epDockSsr === 'member' &&
            container.querySelector('.ep-dock-item')) {
            return;
        }
        const saved = readNav();
        const cur = currentPath();
        // 管理端默认四项同样由服务端渲染（data-ep-dock-ssr="admin"）：若 localStorage
        // 里的自定义导航就是默认顺序，直接沿用 SSR 结果，不重写 innerHTML，避免切页时
        // 底栏先空一下再被脚本填回来；只有真的自定义过才重新渲染。
        if (isAdmin() && container.dataset.epDockSsr === 'admin' &&
            container.querySelector('.ep-dock-item') &&
            container.dataset.epDockKeys === saved.join(',')) {
            return;
        }
        let html = '';
        saved.forEach(function (key) {
            const item = NAV_MAP[key];
            if (!item) return;
            const active = isActiveItem(item, cur);
            const badge = key === 'requests_admin'
                ? '<span id="notify-badge-mobile" class="ep-dock-badge hidden" aria-hidden="true"></span>'
                : '';
            html += '<a class="ep-dock-item' + (active ? ' is-active' : '') + '" href="' + item.url +
                '" data-dock-key="' + key + '" aria-current="' + (active ? 'page' : 'false') + '">' +
                '<span class="ep-dock-icon"><i class="fa-solid ' + item.icon + '"></i>' + badge + '</span>' +
                '<span class="ep-dock-text">' + item.text + '</span></a>';
        });
        container.innerHTML = '<span class="ep-dock-ink" id="ep-dock-ink"></span>' + html;
        container.dataset.epDockKeys = saved.join(',');
        if (saved.indexOf('requests_admin') >= 0 && typeof fetchNotifications === 'function') {
            try { fetchNotifications(); } catch (e) {}
        }
    }

    /* ------------------------------------------------------------------
       墨滴指示块（借鉴 xiaxia-motion 第 37 期「墨滴相连」10-ink 的动势）
       切换入口时：指示块先从旧药丸横向拉长，连成覆盖新旧落点的一颗墨滴，
       再减速收束回新入口并轻微回弹；落点图标同时轻弹一下。
       ------------------------------------------------------------------ */
    let inkLast = null;       // 上一次墨滴落点 {left, width}
    let inkTimer = null;      // 拉伸 → 收束 的阶段定时器
    let inkPopTimer = null;   // 图标轻弹复位

    function prefersReducedMotion() {
        try {
            return !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
        } catch (e) { return false; }
    }

    function popIcon(node) {
        if (!node || !node.classList) return;
        try {
            node.classList.remove('is-pop');
            void node.offsetWidth;   // 强制重排，重启 keyframes
            node.classList.add('is-pop');
            if (inkPopTimer) clearTimeout(inkPopTimer);
            inkPopTimer = setTimeout(function () {
                try { node.classList.remove('is-pop'); } catch (e) {}
            }, 480);
        } catch (e) {}
    }

    function moveInk() {
        const animate = arguments.length ? arguments[0] : true;
        try {
            const items = document.getElementById('mobile-dynamic-nav-container');
            const ink = document.getElementById('ep-dock-ink');
            if (!items || !ink) return;
            const nodes = items.querySelectorAll('.ep-dock-item.is-active');
            const act = nodes && nodes.length ? nodes[0] : null;
            if (!act || !act.getBoundingClientRect || !items.getBoundingClientRect) {
                ink.classList.add('is-hide');
                inkLast = null;
                return;
            }
            const r = act.getBoundingClientRect();
            const pr = items.getBoundingClientRect();
            if (!r || !pr || r.width <= 0) { ink.classList.add('is-hide'); inkLast = null; return; }
            ink.classList.remove('is-hide');
            const target = { left: Math.round(r.left - pr.left), width: Math.round(r.width) };
            if (inkTimer) { clearTimeout(inkTimer); inkTimer = null; }
            const prev = inkLast;
            inkLast = target;

            const canStretch = animate !== false && !!prev && !prefersReducedMotion() &&
                Math.abs(prev.left - target.left) > 1;
            if (!canStretch) {
                ink.classList.remove('is-stretch');
                // 页面刚加载第一次定位时不能走 CSS 的 .32s 缓动，否则墨滴会从最左边滑到当前项，
                // 每次切页都像底栏在抖一下；先关过渡，落位后再恢复供后续切换使用。
                const firstPlace = !prev;
                ink.style.transition = firstPlace ? 'none' : '';
                ink.style.width = target.width + 'px';
                ink.style.transform = 'translateX(' + target.left + 'px)';
                // 墨滴已就位：撤掉首帧兜底药丸，交给墨滴显示选中态
                try { items.classList.add('is-ready'); } catch (e) {}
                if (firstPlace) {
                    requestAnimationFrame(function () {
                        try { ink.style.transition = ''; } catch (e) {}
                    });
                }
                return;
            }

            try { items.classList.add('is-ready'); } catch (e) {}
            // 第一段：从旧落点拉长，覆盖新旧两个落点之间的整段（墨滴被横向拉开）
            const spanLeft = Math.min(prev.left, target.left);
            const spanRight = Math.max(prev.left + prev.width, target.left + target.width);
            ink.style.transition = 'transform .14s cubic-bezier(.22, .72, .3, 1), width .14s cubic-bezier(.22, .72, .3, 1)';
            ink.classList.add('is-stretch');
            ink.style.width = (spanRight - spanLeft) + 'px';
            ink.style.transform = 'translateX(' + spanLeft + 'px)';

            // 第二段：减速收束回新入口，落点处轻微回弹
            inkTimer = setTimeout(function () {
                inkTimer = null;
                try {
                    ink.classList.remove('is-stretch');
                    ink.style.transition = 'transform .26s cubic-bezier(.34, 1.32, .5, 1), width .26s cubic-bezier(.34, 1.32, .5, 1)';
                    ink.style.width = target.width + 'px';
                    ink.style.transform = 'translateX(' + target.left + 'px)';
                } catch (e) {}
            }, 140);
            popIcon(act);
        } catch (e) {}
    }

    function setActiveByKey(activeKey) {
        const nodes = document.querySelectorAll('#mobile-dynamic-nav-container [data-dock-key]');
        const list = Array.from ? Array.from(nodes) : Array.prototype.slice.call(nodes);
        list.forEach(function (el) {
            const key = el.getAttribute('data-dock-key');
            const on = key === activeKey;
            el.classList.toggle('is-active', on);
            el.setAttribute('aria-current', on ? 'page' : 'false');
        });
        moveInk();
    }

    function syncActive(path) {
        const cur = normalizePath(path || currentPath());
        const nodes = document.querySelectorAll('#mobile-dynamic-nav-container [data-dock-key]');
        const list = Array.from ? Array.from(nodes) : Array.prototype.slice.call(nodes);
        list.forEach(function (el) {
            const key = el.getAttribute('data-dock-key');
            const item = NAV_MAP[key];
            const on = isActiveItem(item, cur);
            el.classList.toggle('is-active', on);
            el.setAttribute('aria-current', on ? 'page' : 'false');
        });
        moveInk();
    }

    function renderAndSync() {
        render();
        syncActive();
    }

    function bindDockEvents() {
        const container = document.getElementById('mobile-dynamic-nav-container');
        if (container && !container.dataset.epDockBound) {
            container.dataset.epDockBound = '1';
            container.addEventListener('click', function (ev) {
                const link = ev.target && ev.target.closest ? ev.target.closest('a[data-dock-key]') : null;
                if (!link) return;
                if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey || ev.button === 1) return;
                const key = link.getAttribute('data-dock-key');
                if (key) setActiveByKey(key);
            });
        }
        const menu = document.getElementById('ep-dock-menu-btn');
        if (menu && !menu.dataset.epDockBound) {
            menu.dataset.epDockBound = '1';
            menu.addEventListener('click', openMenu);
        }
    }

    function openMenu() {
        if (typeof toggleBottomSheet === 'function' && document.getElementById('bottom-sheet')) {
            toggleBottomSheet();
        } else {
            openConfig();
        }
    }

    function injectSettingsButton() {
        if (!isAdmin()) return;
        const cont = document.getElementById('sheet-scroll-content');
        if (!cont || document.getElementById('ep-dock-settings-btn')) return;
        const btn = document.createElement('button');
        btn.id = 'ep-dock-settings-btn';
        btn.type = 'button';
        btn.className = 'ep-dock-settings-btn';
        btn.innerHTML = '<i class="fa-solid fa-pen-to-square"></i> 自定义底部导航';
        btn.addEventListener('click', function () { openConfig(); });
        cont.appendChild(btn);
    }

    function showTip(msg) {
        const tip = document.getElementById('ep-dock-modal-tip');
        if (!tip) return;
        if (msg) {
            tip.textContent = msg;
            tip.classList.add('is-show');
        } else {
            tip.textContent = '';
            tip.classList.remove('is-show');
        }
    }

    function buildModal() {
        if (modalBuilt && document.getElementById('ep-dock-config')) return;
        let modal = document.getElementById('ep-dock-config');
        if (!modal) {
            modal = document.createElement('div');
            modal.id = 'ep-dock-config';
            modal.className = 'ep-dock-modal';
            document.body.appendChild(modal);
        }
        const allowed = allowedKeys();
        let rows = '';
        for (let i = 0; i < DOCK_MAX; i++) {
            let opts = '<option value="">不显示</option>';
            allowed.forEach(function (k) {
                opts += '<option value="' + k + '">' + NAV_MAP[k].text + '</option>';
            });
            rows += '<div class="ep-dock-slot"><span class="ep-dock-slot-label">入口 ' + (i + 1) + '</span>' +
                '<select class="ep-dock-select" id="ep-dock-slot-' + i + '" data-dock-slot="' + i + '">' + opts + '</select></div>';
        }
        modal.innerHTML =
            '<div class="ep-dock-modal-card" role="dialog" aria-label="自定义底部导航">' +
                '<div class="ep-dock-modal-head">' +
                    '<h3>自定义底部导航</h3>' +
                    '<p>选择要显示的入口和顺序（最多 ' + DOCK_MAX + ' 个，至少 1 个），保存后立即生效。</p>' +
                '</div>' +
                '<div class="ep-dock-modal-body">' + rows + '</div>' +
                '<div id="ep-dock-modal-tip" class="ep-dock-modal-tip"></div>' +
                '<div class="ep-dock-modal-foot">' +
                    '<button type="button" class="ep-dock-btn" id="ep-dock-cancel">取消</button>' +
                    '<button type="button" class="ep-dock-btn ep-dock-btn-primary" id="ep-dock-save">保存配置</button>' +
                '</div>' +
            '</div>';
        modal.addEventListener('click', function (ev) {
            if (ev.target === modal) closeConfig();
        });
        const cancel = document.getElementById('ep-dock-cancel');
        if (cancel) cancel.addEventListener('click', closeConfig);
        const save = document.getElementById('ep-dock-save');
        if (save) save.addEventListener('click', saveConfig);
        modalBuilt = true;
    }

    function openConfig() {
        const sheet = document.getElementById('bottom-sheet');
        if (sheet && typeof toggleBottomSheet === 'function' && !sheet.classList.contains('translate-y-full')) {
            try { toggleBottomSheet(); } catch (e) {}
        }
        buildModal();
        const modal = document.getElementById('ep-dock-config');
        if (!modal) return;
        const saved = readNav();
        for (let i = 0; i < DOCK_MAX; i++) {
            const sel = document.getElementById('ep-dock-slot-' + i);
            if (sel) sel.value = saved[i] || '';
        }
        showTip('');
        modal.classList.add('is-open');
    }

    function closeConfig() {
        const modal = document.getElementById('ep-dock-config');
        if (modal) modal.classList.remove('is-open');
    }

    function saveConfig() {
        const picked = [];
        for (let i = 0; i < DOCK_MAX; i++) {
            const sel = document.getElementById('ep-dock-slot-' + i);
            const v = sel ? String(sel.value || '') : '';
            if (v) picked.push(v);
        }
        const seen = {};
        let dup = false;
        picked.forEach(function (k) { if (seen[k]) dup = true; seen[k] = true; });
        if (dup) { showTip('同一个入口只能选择一次，请调整后再保存。'); return; }
        if (!picked.length) { showTip('至少保留一个导航入口。'); return; }
        localStorage.setItem(DOCK_KEY, JSON.stringify(picked));
        closeConfig();
        renderAndSync();
    }

    function init() {
        try {
            if (document.body) document.body.classList.add('has-mobile-dock');
            if (!isAdmin()) {
                // 会员只保留四个固定入口：隐藏会打开抽屉/自定义导航的多余「菜单」按钮
                const mb = document.getElementById('ep-dock-menu-btn');
                if (mb) mb.style.display = 'none';
            }
            bindDockEvents();
            renderAndSync();
            setTimeout(moveInk, 60);
            setTimeout(moveInk, 320);
            // 字体加载完 / 旋屏 / 键盘弹出导致宽度变化时，无动画地把墨滴重新对齐落点
            try {
                if (document.fonts && document.fonts.ready && document.fonts.ready.then) {
                    document.fonts.ready.then(function () { inkLast = null; moveInk(false); });
                }
            } catch (e) {}
            let dockResizeTimer = null;
            window.addEventListener('resize', function () {
                if (dockResizeTimer) clearTimeout(dockResizeTimer);
                dockResizeTimer = setTimeout(function () { inkLast = null; moveInk(false); }, 120);
            });
            injectSettingsButton();
            document.addEventListener('keydown', function (ev) { if (ev.key === 'Escape') closeConfig(); });
            document.addEventListener('pageshow', function () { syncActive(); });
            document.addEventListener('popstate', function () { syncActive(); });
            document.addEventListener('visibilitychange', function () { if (!document.hidden) syncActive(); });
        } catch (e) {}
    }

    window.EPMobileDock = {
        render: renderAndSync,
        syncActive: syncActive,
        openMenu: openMenu,
        openConfig: openConfig,
        closeConfig: closeConfig,
        saveConfig: saveConfig,
        readNav: readNav,
        navMap: NAV_MAP
    };
    window.openNavConfigModal = openConfig;
    window.closeNavConfigModal = closeConfig;
    window.saveNavConfig = saveConfig;

    init();
})();
