'use strict';

(function () {
  var KEY = 'dayc_theme';
  var THEMES = [
    { id: 'auto', label: '跟随系统', swatch: 'linear-gradient(135deg,#F4F1EA 50%,#151412 50%)' },
    { id: 'paper', label: '暖白纸墨', swatch: '#F4F1EA' },
    { id: 'dark', label: '深夜墨砚', swatch: '#151412' },
    { id: 'forest', label: '松烟青绿', swatch: '#DCE8DF' },
    { id: 'ocean', label: '海盐晴蓝', swatch: '#DCE6F2' },
    { id: 'midnight', label: '午夜靛蓝', swatch: '#0F1521' }
  ];
  var THEME_COLORS = {
    paper: '#F4F1EA',
    forest: '#ECF2EE',
    ocean: '#EDF2F7',
    dark: '#151412',
    midnight: '#0F1521'
  };

  var media = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
  var deferredPrompt = null;

  function savedMode() {
    try {
      var v = localStorage.getItem(KEY);
      return THEMES.some(function (t) { return t.id === v; }) ? v : 'auto';
    } catch (_) {
      return 'auto';
    }
  }

  function resolveTheme(mode) {
    if (mode === 'auto') {
      return media && media.matches ? 'dark' : 'paper';
    }
    return mode;
  }

  function applyTheme(mode) {
    var actual = resolveTheme(mode);
    document.documentElement.dataset.theme = actual;
    document.documentElement.dataset.themeMode = mode;
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) {
      meta.setAttribute('content', THEME_COLORS[actual] || '#F4F1EA');
    }
    updateUI(mode);
  }

  function setMode(mode) {
    try { localStorage.setItem(KEY, mode); } catch (_) {}
    applyTheme(mode);
  }

  function updateUI(mode) {
    var opts = document.querySelectorAll('.dayc-theme-opt');
    opts.forEach(function (el) {
      el.classList.toggle('is-active', el.dataset.themeId === mode);
    });
    var label = document.getElementById('dayc-theme-label');
    if (label) {
      var found = THEMES.find(function (t) { return t.id === mode; });
      label.textContent = found ? found.label : '主题';
    }
  }

  function mountWidget() {
    if (document.getElementById('dayc-theme-wrap')) return;
    var wrap = document.createElement('div');
    wrap.id = 'dayc-theme-wrap';
    wrap.className = 'dayc-theme-wrap';

    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'dayc-theme-btn';
    btn.setAttribute('aria-label', '切换主题');
    btn.innerHTML = '<span class="dayc-theme-dot" aria-hidden="true"></span><span id="dayc-theme-label">主题</span>';

    var pop = document.createElement('div');
    pop.className = 'dayc-theme-pop';
    pop.hidden = true;

    var title = document.createElement('div');
    title.className = 'dayc-theme-title';
    title.textContent = '界面主题';
    pop.appendChild(title);

    var list = document.createElement('div');
    list.className = 'dayc-theme-list';
    THEMES.forEach(function (t) {
      var opt = document.createElement('button');
      opt.type = 'button';
      opt.className = 'dayc-theme-opt';
      opt.dataset.themeId = t.id;
      opt.innerHTML =
        '<span class="dayc-theme-opt-left">' +
        '<span class="dayc-swatch" style="background:' + t.swatch + '"></span>' +
        '<span>' + t.label + '</span></span>' +
        '<span class="dayc-check">✓</span>';
      opt.addEventListener('click', function () {
        setMode(t.id);
        pop.hidden = true;
      });
      list.appendChild(opt);
    });
    pop.appendChild(list);

    var pwaBox = document.createElement('div');
    pwaBox.id = 'dayc-pwa-install';
    pwaBox.className = 'dayc-pwa-install';
    pwaBox.hidden = !deferredPrompt;
    var pwaBtn = document.createElement('button');
    pwaBtn.type = 'button';
    pwaBtn.className = 'dayc-pwa-btn';
    pwaBtn.textContent = '安装为桌面应用 (PWA)';
    pwaBtn.addEventListener('click', function () {
      if (!deferredPrompt) return;
      deferredPrompt.prompt();
      deferredPrompt.userChoice.finally(function () {
        deferredPrompt = null;
        pwaBox.hidden = true;
      });
    });
    pwaBox.appendChild(pwaBtn);
    pop.appendChild(pwaBox);

    btn.addEventListener('click', function (e) {
      e.stopPropagation();
      pop.hidden = !pop.hidden;
    });
    document.addEventListener('click', function (e) {
      if (!wrap.contains(e.target)) pop.hidden = true;
    });

    wrap.appendChild(pop);
    wrap.appendChild(btn);
    var slot = document.getElementById('dayc-theme-slot') || document.body;
    slot.appendChild(wrap);
    updateUI(savedMode());
  }

  // 立即应用，避免首屏闪烁
  applyTheme(savedMode());

  if (media && media.addEventListener) {
    media.addEventListener('change', function () {
      if (savedMode() === 'auto') applyTheme('auto');
    });
  }

  window.addEventListener('beforeinstallprompt', function (e) {
    e.preventDefault();
    deferredPrompt = e;
    var box = document.getElementById('dayc-pwa-install');
    if (box) box.hidden = false;
  });

  if ('serviceWorker' in navigator) {
    window.addEventListener('load', function () {
      navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(function () {});
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', mountWidget);
  } else {
    mountWidget();
  }
})();
