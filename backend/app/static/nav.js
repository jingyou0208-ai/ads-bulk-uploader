// Shared top navigation, loaded by every page. Styles live in /static/theme.css.
(function () {
  var LINKS = [
    { href: '/bulk-upload', label: 'Create new' },
    { href: '/duplicate', label: 'Duplicate' },
    { href: '/copy-library', label: 'Copy Library' },
    { href: '/friday', label: 'FRIDAY' },
  ];

  var path = location.pathname.replace(/\/+$/, '') || '/';

  var bar = document.createElement('nav');
  bar.id = 'app-nav';
  bar.setAttribute('aria-label', '页面');

  LINKS.forEach(function (item) {
    var a = document.createElement('a');
    a.href = item.href;
    a.textContent = item.label;
    if (path === item.href || path.indexOf(item.href + '/') === 0) a.setAttribute('aria-current', 'page');
    bar.appendChild(a);
  });

  // Signature: which ad account this page is working on, always in view.
  var chip = document.createElement('span');
  chip.className = 'acct';
  chip.hidden = true;
  chip.setAttribute('aria-live', 'polite');
  bar.appendChild(chip);

  var DOTS = ['#FB8404', '#4cc38a', '#5b9cf5', '#c9a227', '#a99ce6'];
  function dot(id) {
    var h = 0;
    for (var i = 0; i < id.length; i++) h = (h * 31 + id.charCodeAt(i)) >>> 0;
    return DOTS[h % DOTS.length];
  }
  function accountSelect() {
    var sels = document.querySelectorAll('select');
    for (var i = 0; i < sels.length; i++) {
      var s = sels[i];
      if (s.offsetParent === null) continue;
      if (/^act_\d+/.test(s.value || '')) return s;
    }
    return null;
  }
  var last = '';
  function update() {
    var s = accountSelect();
    if (!s || s.selectedIndex < 0) { chip.hidden = true; last = ''; return; }
    var key = s.value + '|' + s.options[s.selectedIndex].text;
    if (key === last) return;
    last = key;
    var name = s.options[s.selectedIndex].text.replace(/\s*[—–-]?\s*[（(]?act_\d+[)）]?\s*$/, '').trim() || s.value;
    chip.textContent = '';
    var i = document.createElement('i');
    i.style.background = dot(s.value);
    var b = document.createElement('b');
    b.textContent = name;
    chip.appendChild(i);
    chip.appendChild(document.createTextNode('账户 '));
    chip.appendChild(b);
    chip.title = s.value;
    chip.hidden = false;
  }
  document.addEventListener('change', update, true);
  setInterval(update, 1500);

  // Pages whose body is a flex or grid layout would treat the bar as a layout item.
  var bodyDisplay = getComputedStyle(document.body).display;
  if (bodyDisplay.indexOf('flex') !== -1 || bodyDisplay.indexOf('grid') !== -1) {
    bar.style.position = 'fixed';
    bar.style.top = '0';
    bar.style.left = '0';
    bar.style.zIndex = '1000';
  }

  document.body.insertBefore(bar, document.body.firstChild);
  update();
})();
