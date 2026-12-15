/* URLSearchParams —— 轻量查询串小工具
 *
 * 页面里多处用到：
 *   new URLSearchParams(window.location.search).get('uid')
 *   new URLSearchParams({ range: '7d' }).set('limit', 10).toString()
 *
 * 此前全站没有这个类的定义，凡走到这些取数入口的页面都会在控制台报
 * 「URLSearchParams is not defined」，并且取数函数当场中断。
 * 这里提供最小可用的同步实现：入参可为查询串 / 完整 URL / 普通对象，
 * 支持 get / has / set / delete / toString。
 */
function URLSearchParams(input) {
    var list = [];
    var self = this;

    function findIdx(k) {
        k = String(k);
        for (var i = 0; i < list.length; i++) {
            if (list[i][0] === k) return i;
        }
        return -1;
    }

    function put(k, v) {
        k = String(k);
        if (!k) return;
        v = (v == null) ? '' : String(v);
        var i = findIdx(k);
        if (i >= 0) list[i][1] = v;
        else list.push([k, v]);
    }

    function decode(s) {
        try { return decodeURIComponent(s); } catch (e) { return s; }
    }

    function parseString(src) {
        src = String(src || '');
        var q = src;
        var p1 = q.indexOf('?');
        if (p1 >= 0) q = q.slice(p1 + 1);
        var p2 = q.indexOf('#');
        if (p2 >= 0) q = q.slice(0, p2);
        if (!q) return;
        q.split('&').forEach(function (part) {
            if (!part) return;
            var e = part.indexOf('=');
            var k = e >= 0 ? part.slice(0, e) : part;
            var v = e >= 0 ? part.slice(e + 1) : '';
            put(decode(k), decode(v));
        });
    }

    if (typeof input === 'string') {
        parseString(input);
    } else if (input && typeof input === 'object' && typeof input.length !== 'number') {
        Object.keys(input).forEach(function (k) {
            if (k === 'this') return;
            var v = input[k];
            if (typeof v === 'function' || v === undefined || k.slice(0, 2) === '__') return;
            put(k, v);
        });
    }

    this.get = function (k) {
        var i = findIdx(k);
        return i >= 0 ? list[i][1] : '';
    };
    this.has = function (k) {
        return findIdx(k) >= 0;
    };
    this.set = function (k, v) {
        put(k, v);
        return self;
    };
    this.delete = function (k) {
        var i = findIdx(k);
        if (i >= 0) list.splice(i, 1);
        return self;
    };
    this.toString = function () {
        return list.map(function (p) {
            var k = p[0], v = p[1];
            try { k = encodeURIComponent(k); } catch (e) {}
            try { v = encodeURIComponent(v); } catch (e) {}
            return k + '=' + v;
        }).join('&');
    };
}
