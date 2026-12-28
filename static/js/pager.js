/* 统一分页组件：EPager.render(el, {page, size, total, onChange, onSize, sizes}) */
(function () {
    function buildList(cur, pages) {
        if (pages <= 7) {
            const out = [];
            for (let i = 1; i <= pages; i++) out.push(i);
            return out;
        }
        const out = [1];
        if (cur > 4) out.push('…');
        const lo = Math.max(2, cur - 1), hi = Math.min(pages - 1, cur + 1);
        for (let i = lo; i <= hi; i++) out.push(i);
        if (cur < pages - 3) out.push('…');
        out.push(pages);
        return out;
    }

    window.EPager = {
        buildList: buildList,
        render: function (el, opts) {
            if (!el) return 1;
            opts = opts || {};
            const size = Math.max(1, parseInt(opts.size, 10) || 20);
            const total = Math.max(0, parseInt(opts.total, 10) || 0);
            const pages = Math.max(1, Math.ceil(total / size));
            const cur = Math.min(Math.max(1, parseInt(opts.page, 10) || 1), pages);
            const sizes = opts.sizes || null;
            const list = buildList(cur, pages);

            let html = '<span class="p-pager-info">共 <b>' + total + '</b> 条 · 第 <b>' + cur + '</b> / <b>' + pages + '</b> 页</span>';
            html += '<div class="p-pager-btns">';
            if (sizes && opts.onSize) {
                html += '<select class="p-pager-size" data-ep-size aria-label="每页条数">';
                sizes.forEach(function (s) {
                    html += '<option value="' + s + '"' + (Number(s) === size ? ' selected' : '') + '>' + s + ' 条/页</option>';
                });
                html += '</select>';
            }
            html += '<button type="button" class="p-pager-btn" data-ep-page="' + (cur - 1) + '"' + (cur <= 1 ? ' disabled' : '') + '>上一页</button>';
            list.forEach(function (p) {
                if (p === '…') {
                    html += '<span class="p-pager-ellipsis">…</span>';
                    return;
                }
                html += '<button type="button" class="p-pager-btn' + (p === cur ? ' is-active' : '') + '" data-ep-page="' + p + '"' + (p === cur ? ' disabled' : '') + '>' + p + '</button>';
            });
            html += '<button type="button" class="p-pager-btn" data-ep-page="' + (cur + 1) + '"' + (cur >= pages ? ' disabled' : '') + '>下一页</button>';
            html += '</div>';
            el.innerHTML = html;

            el.querySelectorAll('[data-ep-page]').forEach(function (btn) {
                btn.addEventListener('click', function () {
                    const p = parseInt(btn.getAttribute('data-ep-page'), 10);
                    if (!p || p < 1 || p > pages || p === cur) return;
                    if (typeof opts.onChange === 'function') opts.onChange(p, size);
                });
            });
            const sel = el.querySelector('[data-ep-size]');
            if (sel && opts.onSize) {
                sel.addEventListener('change', function () {
                    const s = parseInt(sel.value, 10) || size;
                    if (typeof opts.onSize === 'function') opts.onSize(s);
                });
            }
            return cur;
        }
    };
})();
