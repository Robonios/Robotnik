/* Robotnik front door (index.html), simplified on 6 December 2026.
   - The stack map: index members per cell, from the stack section of
     data/index/index_summary.json. The page computes no figures and shows no index
     levels or returns.
   - The tier marquee.
   - Two robots, layered from the files in assets/robot/ and placed by robot.json.
   - Every Request access button opens the request-access form that js/nav.js builds
     (openEarlyAccess). */
(function () {
  'use strict';
  var reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  function $(id) { return document.getElementById(id); }
  function isNum(x) { return typeof x === 'number' && isFinite(x); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  /* ---------- request access ---------- */
  [].forEach.call(document.querySelectorAll('[data-access]'), function (b) {
    b.addEventListener('click', function (e) {
      e.preventDefault();
      if (typeof window.openEarlyAccess === 'function') window.openEarlyAccess();
    });
  });

  // One request feeds the stack map.
  var SUMMARY = 'data/index/index_summary.json';
  var MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  function fmtDate(s) {                       // "2026-10-26" -> "26 Oct 2026"
    var m = /^(\d{4})-(\d{2})(?:-(\d{2}))?/.exec(String(s || ''));
    if (!m) return '';
    return (m[3] ? parseInt(m[3], 10) + ' ' : '') + MON[+m[2] - 1] + ' ' + m[1];
  }
  var feed = fetch(SUMMARY, { cache: 'no-cache' })
    .then(function (r) { if (!r.ok) throw new Error(SUMMARY + ': HTTP ' + r.status); return r.json(); });

  /* ---------- marquee of the eight tiers ---------- */
  var TIERS = ['Upstream Materials', 'IP & Design', 'Capital Equipment', 'Fabrication & Manufacturing', 'Components & Subsystems', 'System Integration', 'Deployment & Operation', 'Software & Services'];
  var once = TIERS.map(function (n, i) { return '<span><small>0' + (i + 1) + '</small>' + esc(n) + '</span>'; }).join('');
  $('marq').innerHTML = once + once;

  /* ---------- the stack map: index members per cell, tiers in the locked order ---------- */
  // Rows run Materials, Semiconductors, Robotics, Space; columns follow TIERS. The grid is
  // drawn at once and the counts arrive with the feed: stack.cells in index_summary.json,
  // built daily from the index membership (data/index/weights.json).
  var SECT = [
    { n: 'Materials', k: '--ma' }, { n: 'Semiconductors', k: '--se' },
    { n: 'Robotics', k: '--ro' }, { n: 'Space', k: '--sp' }
  ];
  var map = $('map'), h = '<div class="th" aria-hidden="true"></div>';
  TIERS.forEach(function (n, i) { h += '<div class="th"><b>0' + (i + 1) + '</b><span>' + esc(n) + '</span></div>'; });
  SECT.forEach(function (s, r) {
    h += '<div class="sl" style="--sc:var(' + s.k + ')"><i style="background:var(' + s.k + ')"></i>' + s.n + '</div>';
    TIERS.forEach(function (t, c) {
      var id = 'm' + r + '_' + c;
      h += '<div class="cell" id="' + id + '"></div>';
    });
  });
  map.innerHTML = h;

  // stack.cells as a grid of counts, rows in SECT order and columns in TIERS order; a cell
  // naming a sector or tier the page does not draw is left out.
  function countsFrom(stack) {
    if (!stack || !Array.isArray(stack.cells)) return null;
    var names = SECT.map(function (s) { return s.n; });
    var grid = SECT.map(function () { return TIERS.map(function () { return 0; }); });
    stack.cells.forEach(function (cell) {
      var r = names.indexOf(cell && cell.sector), c = TIERS.indexOf(cell && cell.tier);
      if (r >= 0 && c >= 0 && isNum(cell.members)) grid[r][c] = cell.members;
    });
    return grid;
  }
  // Three or more members show the count; one or two are withheld; empty cells stay inert.
  // Without the feed's stack the cells stay empty and the note says the counts are missing:
  // the page never shows counts it did not read.
  function fillMap(stack) {
    var grid = countsFrom(stack), live = !!grid;
    if (!live) grid = SECT.map(function () { return TIERS.map(function () { return 0; }); });
    SECT.forEach(function (s, r) {
      grid[r].forEach(function (v, c) {
        var el = $('m' + r + '_' + c), full = v >= 3, thin = v > 0 && v < 3;
        el.classList.toggle('full', full);
        el.classList.toggle('thin', thin);
        if (full) el.style.setProperty('--sc', 'var(' + s.k + ')'); else el.style.removeProperty('--sc');
        el.innerHTML = (full ? '<div class="n">' + v + '</div><div class="u">companies</div>'
          : thin ? '<div class="n">' + v + (v === 1 ? ' company' : ' companies') + '</div><div class="u">Figures withheld</div>'
          : '');
      });
    });
    $('mapnote').textContent = live
      ? 'Counts: index members per cell' + (fmtDate(stack.as_of) ? ', as of ' + fmtDate(stack.as_of) : '') + '.'
      : 'Index member counts are unavailable at the moment.';
  }

  // The map's counts come from the feed's stack; without it the map says so.
  feed.then(function (j) { fillMap(j && j.stack); }, function () { fillMap(null); });

  /* ---------- the robots: head sheet inside a glass helmet; glances, blinks, spins on click ---------- */
  var BOT = 'assets/robot/';
  var stages = [].slice.call(document.querySelectorAll('.stage'));
  if (reduce) {
    // He stays still, so the label offers no spin.
    stages.forEach(function (st) {
      var b = st.querySelector('.robot');
      if (b) b.setAttribute('aria-label', b.getAttribute('aria-label').replace(/ Press to make him spin his head\.$/, ''));
    });
  }
  // The head sheet is requested once the page has first appeared: after the load event,
  // or after 3 seconds if a slow third-party script holds that event back.
  function afterFirstLoad(fn) {
    var done = false;
    function go() { if (!done) { done = true; fn(); } }
    if (document.readyState === 'complete') setTimeout(go, 0);
    else { window.addEventListener('load', go); setTimeout(go, 3000); }
  }
  function setUp(cfg) {
    var W = cfg.body[0], H = cfg.body[1], cols = cfg.cols, rows = cfg.rows, N = cfg.n, BL = cfg.blink;
    var heads = [];
    function box(el, x, y, w, hh) {
      el.style.left = (x / W * 100).toFixed(4) + '%';
      el.style.top = (y / H * 100).toFixed(4) + '%';
      el.style.width = (w / W * 100).toFixed(4) + '%';
      el.style.height = (hh / H * 100).toFixed(4) + '%';
    }
    function wrap(f) { return ((f % N) + N) % N; }
    function delta(a, b) { var d = wrap(b - a); return d > N / 2 ? d - N : d; }
    function frameFor(deg) { return wrap(Math.round(deg / (360 / N))); }
    function easeOut(u) { return 1 - Math.pow(1 - u, 3); }

    stages.forEach(function (stage) {
      var btn = stage.querySelector('.robot'), head = stage.querySelector('.rb-h'), glass = stage.querySelector('.rb-g');
      if (!btn || !head || !glass) return;
      btn.style.aspectRatio = W + ' / ' + H;
      box(head, cfg.head[0], cfg.head[1], cfg.frame[0], cfg.frame[1]);
      head.style.backgroundSize = (cols * 100) + '% ' + (rows * 100) + '%';
      box(glass, cfg.glass[0], cfg.glass[1], cfg.glass[2], cfg.glass[3]);
      glass.style.backgroundImage = 'url(' + BOT + 'robot-glass.webp)';
      heads.push(head);

      var rest = +stage.getAttribute('data-rest') || 0;
      var gl = (stage.getAttribute('data-glances') || '0').split(',').map(Number);
      var t0 = performance.now();
      var R = { cur: rest, tgt: rest, spin: null, blink: 0, nextBlink: t0 + 1800 + Math.random() * 2000, step: 0, gi: -1, nextGlance: t0 + 2400, vis: true, raf: 0, shown: -1 };
      // Frame k of the sheet: angles 0 to N-1 in 360/N degree steps, then the blink frames.
      function show() {
        var k = R.cur;
        if (R.blink) { var b = BL.indexOf(R.cur); if (b >= 0) k = N + b; }
        if (k === R.shown) return;
        R.shown = k;
        head.style.backgroundPosition = (k % cols) * (100 / (cols - 1)) + '% ' + Math.floor(k / cols) * (100 / (rows - 1)) + '%';
      }
      function tick(now) {
        if (R.spin) {
          var u = (now - R.spin.t0) / 1150;
          if (u >= 1) { R.spin = null; R.cur = R.tgt; } else R.cur = wrap(R.spin.from + Math.round(easeOut(u) * N));
        } else {
          if (now > R.nextGlance) {
            R.gi = (R.gi + 1) % gl.length;
            R.tgt = frameFor(gl[R.gi]);
            R.nextGlance = now + (gl[R.gi] === 0 || R.tgt === rest ? 4200 + Math.random() * 2400 : 1700);
          }
          if (R.cur !== R.tgt && now - R.step > 38) { R.cur = wrap(R.cur + Math.sign(delta(R.cur, R.tgt))); R.step = now; }
        }
        if (!R.blink && now > R.nextBlink && !R.spin) R.blink = now;
        if (R.blink && now - R.blink > 130) { R.blink = 0; R.nextBlink = now + 2400 + Math.random() * 3600; }
        show();
        R.raf = R.vis ? requestAnimationFrame(tick) : 0;
      }
      // A full turn of the head on click, Enter or tap.
      btn.addEventListener('click', function () {
        if (reduce || R.spin) return;
        R.spin = { t0: performance.now(), from: R.cur };
        R.tgt = R.cur;
      });
      show();
      if (!reduce) {
        if ('IntersectionObserver' in window) {
          new IntersectionObserver(function (en) {
            R.vis = en[en.length - 1].isIntersecting;
            if (R.vis && !R.raf) R.raf = requestAnimationFrame(tick);
          }).observe(stage);
        }
        R.raf = requestAnimationFrame(tick);
      }
    });

    afterFirstLoad(function () {
      var img = new Image(), src = BOT + 'robot-head.webp';
      img.src = src;
      (img.decode ? img.decode() : new Promise(function (ok, no) { img.onload = ok; img.onerror = no; }))
        .then(function () {
          heads.forEach(function (hd) { hd.style.backgroundImage = 'url(' + src + ')'; });
          requestAnimationFrame(function () { heads.forEach(function (hd) { hd.classList.add('on'); }); });
        })
        .catch(function () {});
    });
  }
  fetch(BOT + 'robot.json')
    .then(function (r) { if (!r.ok) throw new Error(BOT + 'robot.json: HTTP ' + r.status); return r.json(); })
    .then(setUp)
    .catch(function () {});
})();
