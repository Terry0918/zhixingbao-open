/* 执行宝 v1.1.0 · OEM 品牌替换(A5)
 * 拉取 /api/site-config;仅当配置与示例律师默认值不同时才替换页面文本,
 * 默认配置下完全无操作(保证 E2E/冒烟断言全绿)。script/style 文本节点不碰。
 */
(function () {
  var DEFAULTS = { name: '示例律师', phone: '13800000000', wechat: 'your_wechat_id', firm: '示例律师事务所' };
  fetch('/api/site-config').then(function (r) { return r.ok ? r.json() : null; }).then(function (c) {
    if (!c) return;
    var map = [];
    if (c.lawyer_name && c.lawyer_name !== DEFAULTS.name) map.push([DEFAULTS.name, c.lawyer_name]);
    if (c.lawyer_phone && c.lawyer_phone !== DEFAULTS.phone) map.push([DEFAULTS.phone, c.lawyer_phone]);
    if (c.lawyer_wechat && c.lawyer_wechat !== DEFAULTS.wechat) map.push([DEFAULTS.wechat, c.lawyer_wechat]);
    if (c.lawyer_firm && c.lawyer_firm !== DEFAULTS.firm) map.push([DEFAULTS.firm, c.lawyer_firm]);
    if (map.length) {
      var walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
      var nodes = [];
      while (walker.nextNode()) nodes.push(walker.currentNode);
      nodes.forEach(function (n) {
        var p = n.parentNode;
        if (p && /^(SCRIPT|STYLE|NOSCRIPT)$/.test(p.tagName)) return;
        var t = n.nodeValue;
        for (var i = 0; i < map.length; i++) t = t.split(map[i][0]).join(map[i][1]);
        if (t !== n.nodeValue) n.nodeValue = t;
      });
    }
    if (c.qr_url && c.qr_url.indexOf('huang-lawyer-wechat') === -1) {
      document.querySelectorAll('img[src*="huang-lawyer-wechat"],img[src*="wechat_qr_huang"]').forEach(function (img) {
        img.src = c.qr_url;
      });
    }
  }).catch(function () { /* 配置拉取失败保持默认品牌 */ });
})();
