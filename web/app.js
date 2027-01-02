(async function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const uiLang = () => ((window.kledGetLang && window.kledGetLang()) || 'en');
  const localizeDefaultName = (v, ru, en) => ((v === ru || v === en) ? (uiLang() === 'ru' ? ru : en) : (v || ''));
  const W = 64, H = 16, CELL = 10;
  const DEFAULT_SPEED = 25;
  const APP_VERSION = (document.querySelector('meta[name="kled-version"]') || {}).content || '';

  const led = $('led');
  const ctx = led.getContext('2d');
  const off = document.createElement('canvas');
  off.width = W; off.height = H;
  const octx = off.getContext('2d', { willReadFrequently: true });

  const S = {
    connected: false,
    on: true,
    flip: false,
    bright: 80,
    speed: DEFAULT_SPEED,
    preview: 'text',            // text | bitmap | clock | pixels
    bitmap: null,               // ImageBitmap / HTMLImageElement / canvas
    bitmapLabel: '',
    timerPreviewImg: null,
    timerBlinkImg: null,
    text: { text: 'KLED OK', color: '#00ff88', rainbow: false, font: 'pixel', size: 16, effect: 'auto', once: false },
    clock: { color: '#ffffff', h24: true, date: false },
    pixels: new Array(W * H).fill(null),
    connectSplash: null,
    brush: 1,
    textStrip: null,
    textWidth: 0,
    fxSprite: null,
    fxFrames: 0,
    fxInterval: 20,
    fxEffect: 'blink',
    fxOnce: false,
  };

  // ---------------------------------------------------------------- helpers
  function hexToRgb(h) {
    h = h.replace('#', '');
    return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
  }

  let toastTimer = null;
  function toast(msg, isErr) {
    const t = $('toast');
    t.textContent = msg;
    t.className = 'toast show' + (isErr ? ' err' : '');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.className = 'toast'; }, 2600);
  }

  function addLog(msg) {
    const el = $('log');
    const d = new Date();
    const ts = d.toTimeString().slice(0, 8);
    const row = document.createElement('div');
    const sp = document.createElement('span');
    sp.textContent = ts;
    row.appendChild(sp);
    row.appendChild(document.createTextNode(' ' + msg));
    el.prepend(row);
    while (el.children.length > 6) el.lastChild.remove();
  }

  async function api(path, opts) {
    let r;
    try {
      r = await fetch(path, opts);
    } catch (e) {
      throw new Error('нет связи с сервером: ' + e.message);
    }
    let data = null;
    try { data = await r.json(); } catch (e) { /* not json */ }
    if (!r.ok) {
      let d = data && (data.detail || data.error);
      if (d && typeof d !== 'string') d = JSON.stringify(d);
      throw new Error(d || ('HTTP ' + r.status));
    }
    return data;
  }

  // ---------------------------------------------------------------- shared 16-color palette
  // Same 16 colors as the Pixels editor. Every color control in the web UI opens
  // this palette (4x4 grid) and keeps an optional native picker as a fallback for
  // legacy arbitrary colors saved in configs/JSON.
  const COLOR_PALETTE = [
    { hex: '#ffffff', name: 'Белый' },
    { hex: '#9ca3af', name: 'Серый' },
    { hex: '#ff3b30', name: 'Красный' },
    { hex: '#ff6b6b', name: 'Коралловый' },
    { hex: '#ff8c24', name: 'Оранжевый' },
    { hex: '#ffb020', name: 'Янтарный' },
    { hex: '#ffd60a', name: 'Жёлтый' },
    { hex: '#a3e635', name: 'Лайм' },
    { hex: '#00ff88', name: 'Изумрудный' },
    { hex: '#16a34a', name: 'Зелёный' },
    { hex: '#00e5ff', name: 'Голубой' },
    { hex: '#2563eb', name: 'Синий' },
    { hex: '#8b5cf6', name: 'Фиолетовый' },
    { hex: '#d946ef', name: 'Пурпурный' },
    { hex: '#ff4da6', name: 'Розовый' },
    { hex: '#9a5b25', name: 'Коричневый' },
  ];
  function normColorHex(v, fb) {
    let s = String(v == null ? '' : v).trim().replace(/^#/, '');
    if (/^[0-9a-fA-F]{3}$/.test(s)) s = s.split('').map((ch) => ch + ch).join('');
    if (/^[0-9a-fA-F]{6}$/.test(s)) return '#' + s.toLowerCase();
    return fb || '';
  }
  function paletteSwatchesHtml(activeHex) {
    const cur = normColorHex(activeHex, '');
    return COLOR_PALETTE.map((c) =>
      '<button type="button" class="pix-swatch' + (c.hex === cur ? ' active' : '') +
      '" data-col="' + c.hex + '" style="--sw:' + c.hex + '" title="' + c.name + ' (' + c.hex + ')" role="radio" aria-checked="' + (c.hex === cur ? 'true' : 'false') + '" aria-label="' + c.name + '"></button>'
    ).join('');
  }

  let kcpPop = null;
  let kcpOpen = null;

  function applyPickerColor(input, hex) {
    const val = normColorHex(hex, '#00ff88');
    input.value = val;
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
  }
  function closeColorPalette() {
    if (!kcpOpen) return null;
    const ref = kcpOpen;
    kcpOpen = null;
    if (ref.trigger) ref.trigger.setAttribute('aria-expanded', 'false');
    if (kcpPop) kcpPop.classList.remove('open');
    return ref;
  }
  function positionKcpPop() {
    if (!kcpOpen || !kcpPop) return;
    const r = kcpOpen.trigger.getBoundingClientRect();
    const vw = document.documentElement.clientWidth || window.innerWidth;
    const vh = document.documentElement.clientHeight || window.innerHeight;
    const pw = kcpPop.offsetWidth, ph = kcpPop.offsetHeight;
    let left = r.left;
    if (left + pw > vw - 8) left = vw - pw - 8;
    if (left < 8) left = 8;
    let top = r.bottom + 6;
    if (top + ph > vh - 8) top = r.top - ph - 6;
    top = Math.max(8, Math.min(top, vh - ph - 8));
    kcpPop.style.left = Math.round(left) + 'px';
    kcpPop.style.top = Math.round(top) + 'px';
  }
  function openNativeCustomColor(input) {
    const tmp = document.createElement('input');
    tmp.type = 'color';
    tmp.value = normColorHex(input.value, '#00ff88');
    tmp.className = 'kcp-native-picker';
    document.body.appendChild(tmp);
    let done = false;
    const cleanup = () => {
      if (done) return;
      done = true;
      window.removeEventListener('focus', onFocus);
      try { tmp.remove(); } catch (e) { /* ignore */ }
    };
    const onFocus = () => setTimeout(() => { if (!done) cleanup(); }, 400);
    tmp.addEventListener('input', () => applyPickerColor(input, tmp.value));
    tmp.addEventListener('change', () => { applyPickerColor(input, tmp.value); cleanup(); });
    window.addEventListener('focus', onFocus);
    try { tmp.click(); } catch (e) { cleanup(); }
  }
  function ensureKcpPop() {
    if (kcpPop) return kcpPop;
    kcpPop = document.createElement('div');
    kcpPop.className = 'kcp-pop';
    kcpPop.setAttribute('role', 'dialog');
    kcpPop.setAttribute('aria-label', 'Палитра (16 цветов)');
    kcpPop.addEventListener('click', (e) => {
      if (!kcpOpen) return;
      const sw = e.target.closest('.pix-swatch[data-col]');
      if (sw) {
        const ref = kcpOpen;
        closeColorPalette();
        if (!ref.input || !ref.input.isConnected) return;
        applyPickerColor(ref.input, sw.dataset.col);
        if (ref.trigger) ref.trigger.focus({ preventScroll: true });
        return;
      }
      const custom = e.target.closest('[data-kcp-custom]');
      if (custom) {
        const ref = kcpOpen;
        closeColorPalette();
        if (ref.input && ref.input.isConnected) openNativeCustomColor(ref.input);
      }
    });
    document.body.appendChild(kcpPop);
    return kcpPop;
  }
  function openColorPalette(ref) {
    if (!ref || !ref.input || !ref.input.isConnected) return;
    if (kcpOpen && kcpOpen.input === ref.input) { closeColorPalette(); return; }
    closeColorPalette();
    const pop = ensureKcpPop();
    const cur = normColorHex(ref.input.value, '#00ff88');
    pop.innerHTML =
      '<div class="kcp-pop-head">' +
        '<span class="kcp-pop-title">Палитра (16 цветов)</span>' +
        '<span class="kcp-pop-cur"><span class="kcp-dot" style="--sw:' + cur + '"></span><span class="kcp-hex" data-kcp-hex>' + cur + '</span></span>' +
      '</div>' +
      '<div class="kcp-grid" role="radiogroup" aria-label="Палитра 16 цветов">' + paletteSwatchesHtml(cur) + '</div>' +
      '<div class="kcp-pop-foot">' +
        '<button type="button" class="kcp-custom" data-kcp-custom>Другой цвет…</button>' +
      '</div>';
    kcpOpen = { input: ref.input, trigger: ref.trigger };
    ref.trigger.setAttribute('aria-expanded', 'true');
    pop.classList.add('open');
    positionKcpPop();
    const focusEl = pop.querySelector('.pix-swatch.active') || pop.querySelector('.pix-swatch');
    if (focusEl) { try { focusEl.focus({ preventScroll: true }); } catch (e) { /* ignore */ } }
  }
  document.addEventListener('click', (e) => {
    if (!kcpOpen) return;
    if (kcpPop && kcpPop.contains(e.target)) return;
    if (kcpOpen.trigger && kcpOpen.trigger.contains(e.target)) return;
    closeColorPalette();
  });
  document.addEventListener('keydown', (e) => {
    if (!kcpOpen) return;
    if (e.key === 'Escape') {
      e.preventDefault();
      const ref = closeColorPalette();
      if (ref && ref.trigger) ref.trigger.focus({ preventScroll: true });
      return;
    }
    const cur = e.target && e.target.closest ? e.target.closest('.kcp-pop .pix-swatch') : null;
    if (cur && (e.key === 'ArrowLeft' || e.key === 'ArrowRight' || e.key === 'ArrowUp' || e.key === 'ArrowDown')) {
      const all = Array.from(kcpPop.querySelectorAll('.pix-swatch'));
      const idx = all.indexOf(cur);
      if (idx < 0) return;
      const step = (e.key === 'ArrowLeft' || e.key === 'ArrowRight') ? 1 : 4;
      const dir = (e.key === 'ArrowLeft' || e.key === 'ArrowUp') ? -1 : 1;
      const next = all[(idx + dir * step + all.length) % all.length];
      e.preventDefault();
      if (next) next.focus();
    }
  });
  window.addEventListener('resize', positionKcpPop);
  window.addEventListener('scroll', () => { if (kcpOpen) positionKcpPop(); }, true);

  function enhanceColorPickers(root) {
    const scope = root || document;
    const list = [];
    if (scope.nodeType === 1 && scope.matches && scope.matches('[data-kcp-color]')) list.push(scope);
    if (scope.querySelectorAll) scope.querySelectorAll('[data-kcp-color]').forEach((el) => list.push(el));
    list.forEach((input) => {
      if (!input || input.dataset.kcpReady === '1') return;
      input.dataset.kcpReady = '1';
      const wrap = document.createElement('span');
      wrap.className = 'kcp';
      const trigger = document.createElement('button');
      trigger.type = 'button';
      trigger.className = 'kcp-trigger';
      trigger.setAttribute('aria-haspopup', 'dialog');
      trigger.setAttribute('aria-expanded', 'false');
      trigger.setAttribute('aria-label', 'Палитра (16 цветов)');
      trigger.setAttribute('title', 'Палитра (16 цветов)');
      if (input.id) trigger.id = input.id + 'PaletteBtn';
      const sw = document.createElement('span');
      sw.className = 'kcp-swatch';
      trigger.appendChild(sw);
      input.parentNode.insertBefore(wrap, input);
      wrap.appendChild(trigger);
      wrap.appendChild(input);
      input.classList.add('kcp-input');
      if (input.id) {
        const lbl = document.querySelector('label[for="' + input.id + '"]');
        if (lbl) lbl.htmlFor = trigger.id;
      }
      const valDesc = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
      function sync() {
        const cur = normColorHex(valDesc.get.call(input), '#00ff88');
        sw.style.setProperty('--sw', cur);
        trigger.dataset.hex = cur;
      }
      Object.defineProperty(input, 'value', {
        configurable: true,
        get() { return valDesc.get.call(input); },
        set(v) { valDesc.set.call(input, v); sync(); },
      });
      input.addEventListener('input', sync);
      input.addEventListener('change', sync);
      trigger.addEventListener('click', (e) => {
        e.preventDefault();
        openColorPalette({ input, trigger });
      });
      sync();
    });
    if (kcpOpen && (!kcpOpen.input || !kcpOpen.input.isConnected)) closeColorPalette();
  }
  enhanceColorPickers(document);

  // ---------------------------------------------------------------- preview
  let tmpCanvas = document.createElement('canvas');
  let tmpCtx = tmpCanvas.getContext('2d', { willReadFrequently: true });

  function hslToRgb(h, s, l) {
    let r, g, b;
    if (s === 0) { r = g = b = l; }
    else {
      const hue2rgb = (p, q, t) => {
        if (t < 0) t += 1;
        if (t > 1) t -= 1;
        if (t < 1 / 6) return p + (q - p) * 6 * t;
        if (t < 1 / 2) return q;
        if (t < 2 / 3) return p + (q - p) * (2 / 3 - t) * 6;
        return p;
      };
      const q = l < 0.5 ? l * (1 + s) : l + s - l * s;
      const p2 = 2 * l - q;
      r = hue2rgb(p2, q, h + 1 / 3);
      g = hue2rgb(p2, q, h);
      b = hue2rgb(p2, q, h - 1 / 3);
    }
    return [Math.round(r * 255), Math.round(g * 255), Math.round(b * 255)];
  }

  // Короткий текст (≤64 px) показывается статично: полоска приходит с моста тем же PNG,
  // что уходит на панель. Вся прокрутка и эффекты идут через fx-спрайт (кадр в кадр с панелью).
  function drawTextFrame(t) {
    octx.fillStyle = '#000';
    octx.fillRect(0, 0, W, H);
    const strip = S.textStrip;
    if (!strip) return { label: 'текст…' };
    const total = S.textWidth || strip.width;
    const x = Math.round((W - total) / 2);
    octx.imageSmoothingEnabled = false;
    octx.drawImage(strip, x, 0);
    return { label: 'статично · ' + total + ' px' };
  }

  let fxFrameIdx = 0, fxAccumMs = 0, fxLastTs = performance.now(), fxOnceDone = false;
  const FX_NAMES = {
    scroll_left: 'бегущая влево', scroll_right: 'бегущая вправо',
    blink: 'мигание', typewriter: 'печатная машинка', slide: 'пролистывание', decode: 'декодирование',
    scanline: 'сканирование', wave: 'волна', pulse: 'дыхание', glitch: 'глитч', hue: 'перелив цвета', reveal: 'проявление',
  };
  function drawFxFrame() {
    octx.fillStyle = '#000';
    octx.fillRect(0, 0, W, H);
    const nowMs = performance.now();
    const dt = Math.min(250, Math.max(0, nowMs - fxLastTs));
    fxLastTs = nowMs;
    if (!S.fxSprite || !S.fxFrames) return { label: 'эффект…' };
    const title = FX_NAMES[S.fxEffect] || S.fxEffect;
    if (S.fxFrames <= 1 || S.fxInterval <= 0) {
      octx.imageSmoothingEnabled = false;
      octx.drawImage(S.fxSprite, 0, 0, W, H, 0, 0, W, H);
      return { label: title + ' · стоп (скорость 0)' };
    }
    const iv = Math.max(15, S.fxInterval);
    if (S.fxOnce) {
      if (fxOnceDone) {
        return { label: title + ' · завершено (1 раз) · экран выключен' };
      }
      fxAccumMs += dt;
      if (fxAccumMs >= iv) {
        const adv = Math.floor(fxAccumMs / iv);
        fxFrameIdx += adv;
        fxAccumMs -= adv * iv;
        if (fxFrameIdx >= S.fxFrames) {
          fxOnceDone = true;
          return { label: title + ' · завершено (1 раз) · экран выключен' };
        }
      }
    } else {
      fxAccumMs += dt;
      if (fxAccumMs >= iv) {
        const adv = Math.floor(fxAccumMs / iv);
        fxFrameIdx = (fxFrameIdx + adv) % S.fxFrames;
        fxAccumMs -= adv * iv;
      } else if (fxFrameIdx >= S.fxFrames) {
        fxFrameIdx = fxFrameIdx % S.fxFrames;
      }
    }
    octx.imageSmoothingEnabled = false;
    octx.drawImage(S.fxSprite, fxFrameIdx * W, 0, W, H, 0, 0, W, H);
    const cyc = ((S.fxFrames * iv) / 1000).toFixed(1);
    return { label: title + (S.fxOnce ? ' · 1 раз (' + cyc + ' с)' : ' · ' + cyc + ' с/цикл') };
  }

  function drawBitmapFrame() {
    octx.fillStyle = '#000';
    octx.fillRect(0, 0, W, H);
    const bmp = S.bitmap;
    if (bmp) {
      try {
        octx.imageSmoothingEnabled = false;
        octx.drawImage(bmp, 0, 0, W, H);
      } catch (e) { /* ignore */ }
    }
    return { label: S.bitmapLabel || 'сцена не выбрана' };
  }

  function drawClockFrame() {
    octx.fillStyle = '#000';
    octx.fillRect(0, 0, W, H);
    const img = S.clockPreviewImg;
    if (img) {
      octx.imageSmoothingEnabled = false;
      octx.drawImage(img, 0, 0, W, H);
    }
    const st = clockState.styles.find((x) => x.id === clockState.style);
    return { label: 'часы · ' + (st ? st.name : clockState.style) + ' · стиль проекта' };
  }

  function drawPixelsFrame() {
    octx.fillStyle = '#000';
    octx.fillRect(0, 0, W, H);
    for (let y = 0; y < H; y++) {
      for (let x = 0; x < W; x++) {
        const c = S.pixels[y * W + x];
        if (c) { octx.fillStyle = c; octx.fillRect(x, y, 1, 1); }
      }
    }
    return { label: 'пиксель-арт · ' + S.pixels.filter(Boolean).length + ' px' };
  }

  // Connection splash: plays the same frames the panel shows right after connect.
  function splashPlaying() {
    return !!(S.connectSplash && performance.now() < S.connectSplash.until);
  }
  function drawConnectSplash() {
    octx.fillStyle = '#000';
    octx.fillRect(0, 0, W, H);
    const sp = S.connectSplash;
    if (!sp || !sp.img || !sp.frames) return { label: 'подключение…' };
    const elapsed = Math.max(0, performance.now() - sp.start);
    const idx = Math.floor(elapsed / Math.max(20, sp.interval)) % sp.frames;
    octx.imageSmoothingEnabled = false;
    octx.drawImage(sp.img, idx * W, 0, W, H, 0, 0, W, H);
    return { label: sp.label || 'подключение к панели…' };
  }
  async function playLocalSplash(url, label, durationMs) {
    try {
      const r = await fetch(url, { cache: 'no-store' });
      if (!r.ok) return;
      const blob = await r.blob();
      const objUrl = URL.createObjectURL(blob);
      const img = new Image();
      img.src = objUrl;
      try { await img.decode(); } catch (e) { /* ignore */ }
      if (S.connectSplash && S.connectSplash.url) URL.revokeObjectURL(S.connectSplash.url);
      S.connectSplash = {
        img, url: objUrl, frames: +(r.headers.get('X-Frames') || 1),
        interval: +(r.headers.get('X-Interval') || 100),
        start: performance.now(), until: performance.now() + durationMs, label,
      };
    } catch (e) { /* ignore */ }
  }
  function playDisconnectSplash() {
    return playLocalSplash('/api/disconnect/splash/sprite', 'отключение…', 2000);
  }
  let splashLoading = false;
  async function playConnectSplash() {
    if (splashPlaying() || splashLoading) return;
    let st;
    try { st = await api('/api/connect/splash'); } catch (e) { return; }
    if (!st.active || !st.remaining_ms) return;
    if (splashPlaying() || splashLoading) return;
    splashLoading = true;
    try {
      const r = await fetch('/api/connect/splash/sprite', { cache: 'no-store' });
      if (!r.ok) return;
      const blob = await r.blob();
      const url = URL.createObjectURL(blob);
      const img = new Image();
      img.src = url;
      try { await img.decode(); } catch (e) { /* ignore */ }
      let rem = st.remaining_ms;
      try {
        const st2 = await api('/api/connect/splash');
        if (st2.active && st2.remaining_ms) rem = st2.remaining_ms;
        else rem = 0;
      } catch (e) { /* keep first estimate */ }
      if (rem <= 0) { URL.revokeObjectURL(url); return; }
      if (S.connectSplash && S.connectSplash.url) URL.revokeObjectURL(S.connectSplash.url);
      S.connectSplash = {
        img, url, frames: +(r.headers.get('X-Frames') || 1),
        interval: +(r.headers.get('X-Interval') || 100),
        start: performance.now(), until: performance.now() + rem,
      };
    } catch (e) { /* ignore */ }
    finally { splashLoading = false; }
  }

  // Web previews must stay readable even at the panel's minimum brightness (1 %):
  // the panel is still faintly lit there, so the web preview uses a 12 % visibility floor.
  const PREVIEW_FLOOR = 0.12;
  function previewBrightness() {
    if (!S.on) return 0;
    const raw = Math.max(0, Math.min(1, S.bright / 100));
    return Math.min(1, PREVIEW_FLOOR + (1 - PREVIEW_FLOOR) * raw);
  }
  function applyPreviewBrightness() {
    // Brightness applies ONLY to the physical panel and the main right-hand Preview canvas
    // (drawn in paint()); selection cards in tabs always render at 100 % readability.
    document.documentElement.style.removeProperty('--preview-bright');
  }
  function paint(frameInfo) {
    ctx.clearRect(0, 0, led.width, led.height);
    const img = octx.getImageData(0, 0, W, H).data;
    const k = previewBrightness();
    for (let y = 0; y < H; y++) {
      for (let x = 0; x < W; x++) {
        const i = (y * W + x) * 4;
        const on = k > 0 && img[i + 3] > 90;
        ctx.beginPath();
        if (on) {
          // Same linear brightness scale as the panel: RGB × (brightness / 100).
          ctx.fillStyle = 'rgb(' + Math.round(img[i] * k) + ',' + Math.round(img[i + 1] * k) + ',' + Math.round(img[i + 2] * k) + ')';
          ctx.globalAlpha = 1;
        } else {
          ctx.fillStyle = '#141416';
          ctx.globalAlpha = 1;
        }
        ctx.roundRect(x * CELL + 0.75, y * CELL + 0.75, CELL - 1.5, CELL - 1.5, 1.5);
        ctx.fill();
      }
    }
    ctx.globalAlpha = 1;
    $('modeCap').textContent = S.on ? frameInfo.label : 'экран выключен';
  }

  // Live inspector preview: always mirrors what is actually on the panel right now.
  const LIVE = { key: null, label: '', sprite: null, spriteUrl: null, frames: 0, interval: 0, fidx: 0, accum: 0, lastTs: 0, loading: false };
  function drawLiveFrame() {
    octx.fillStyle = '#000';
    octx.fillRect(0, 0, W, H);
    const img = LIVE.sprite;
    if (!img) return { label: LIVE.label || 'превью…' };
    const n = LIVE.frames || 1;
    let idx = 0;
    if (n > 1 && LIVE.interval > 0) {
      const nowMs = performance.now();
      const dt = Math.min(250, Math.max(0, nowMs - LIVE.lastTs));
      LIVE.lastTs = nowMs;
      LIVE.accum += dt;
      if (LIVE.accum >= LIVE.interval) {
        const adv = Math.floor(LIVE.accum / LIVE.interval);
        LIVE.fidx = (LIVE.fidx + adv) % n;
        LIVE.accum -= adv * LIVE.interval;
      }
      idx = LIVE.fidx % n;
    }
    octx.imageSmoothingEnabled = false;
    octx.drawImage(img, idx * W, 0, W, H, 0, 0, W, H);
    return { label: LIVE.label || 'превью' };
  }
  let livePollTimer = null;
  function scheduleNextLivePoll() {
    clearTimeout(livePollTimer);
    livePollTimer = setTimeout(pollLive, LIVE.fast ? 250 : 800);
  }
  async function pollLive() {
    if (LIVE.loading) return;
    LIVE.loading = true;
    try {
      const meta = await api('/api/panel/live?have=' + encodeURIComponent(LIVE.key || ''));
      if (meta) LIVE.fast = !!meta.fast;
      if (meta && meta.key !== LIVE.key) {
        if (meta.sprite_b64) {
          const img = new Image();
          img.src = 'data:image/png;base64,' + meta.sprite_b64;
          try { await img.decode(); } catch (e) { /* ignore */ }
          if (LIVE.spriteUrl) { URL.revokeObjectURL(LIVE.spriteUrl); LIVE.spriteUrl = null; }
          LIVE.sprite = img;
          LIVE.frames = parseInt(meta.frames || '1', 10) || 1;
          LIVE.interval = parseInt(meta.interval || '0', 10) || 0;
          LIVE.fidx = 0;
          LIVE.accum = 0;
          LIVE.lastTs = performance.now();
          LIVE.key = meta.key;
        } else {
          const r = await fetch('/api/panel/live/sprite?t=' + Date.now(), { cache: 'no-store' });
          if (r.ok) {
            const n = parseInt(r.headers.get('X-Frames') || '1', 10) || 1;
            const iv = parseInt(r.headers.get('X-Interval') || '0', 10) || 0;
            const url = URL.createObjectURL(await r.blob());
            const img = new Image();
            img.src = url;
            try { await img.decode(); } catch (e) { /* ignore */ }
            if (LIVE.spriteUrl) URL.revokeObjectURL(LIVE.spriteUrl);
            LIVE.sprite = img;
            LIVE.spriteUrl = url;
            LIVE.frames = n;
            LIVE.interval = iv;
            LIVE.fidx = 0;
            LIVE.accum = 0;
            LIVE.lastTs = performance.now();
            LIVE.key = meta.key;
          }
        }
      }
      if (meta && meta.label) LIVE.label = meta.label;
    } catch (e) { /* keep last preview */ }
    finally {
      LIVE.loading = false;
      scheduleNextLivePoll();
    }
  }

  async function refreshModeStatus() {
    try {
      const ms = await api('/api/modes/status');
      const setVis = (id, on) => { const el = $(id); if (el) el.style.display = on ? '' : 'none'; };
      // While a mode is running only «Стоп» is shown; otherwise only «Старт».
      setVis('stopClock', !!ms.clock); setVis('startClock', !ms.clock);
      setVis('plStop', !!ms.playlist); setVis('plStart', !ms.playlist);
      setVis('evStop', !!ms.events); setVis('evShow', !ms.events);
      setVis('finStop', !!ms.finance); setVis('finShow', !ms.finance);
      setVis('weatherStop', !!ms.weather); setVis('weatherShow', !ms.weather);
      setVis('astroStop', !!ms.astro); setVis('astroShow', !ms.astro);
      setVis('ecoStop', !!ms.eco); setVis('ecoShow', !ms.eco);
      setVis('sensStop', !!ms.sensors); setVis('sensShow', !ms.sensors);
    } catch (e) { /* keep current */ }
  }

  let last = 0;
  function loop(ts) {
    if (ts - last > 14) {
      last = ts;
      const t = ts / 1000;
      if (S.connectSplash && performance.now() >= S.connectSplash.until) {
        try { URL.revokeObjectURL(S.connectSplash.url); } catch (e) { /* ignore */ }
        S.connectSplash = null;
      }
      let info;
      if (S.connectSplash) info = drawConnectSplash();
      else if (LIVE.sprite) info = drawLiveFrame();
      else if (S.preview === 'text') info = drawTextFrame(t);
      else if (S.preview === 'fx') info = drawFxFrame();
      else if (S.preview === 'bitmap') info = drawBitmapFrame();
      else if (S.preview === 'clock') info = drawClockFrame();
      else if (S.preview === 'timer') info = drawTimerFrame();
      else info = drawPixelsFrame();
      paint(info);
    }
    requestAnimationFrame(loop);
  }
  requestAnimationFrame(loop);

  // ---------------------------------------------------------------- status
  async function refreshStatus() {
    let st;
    try {
      st = await api('/api/status');
    } catch (e) {
      st = { connected: false, bridge: false, error: e.message };
    }
    S.connected = !!st.connected;
    const pill = $('statusPill');
    if (st.connected) {
      pill.classList.remove('off');
      $('statusText').textContent = 'Подключено';
      const m = st.model;
      $('sub').textContent = st.name + ' · ' + m.width + '×' + m.height + ' · ' + m.chip + ' · прошивка ' + (st.firmware || '?') + (APP_VERSION ? ' · v' + APP_VERSION : '');
    } else {
      pill.classList.add('off');
      $('statusText').textContent = st.bridge === false ? 'мост недоступен' : 'не подключено';
      $('sub').textContent = (st.error || 'панель не подключена') + (APP_VERSION ? ' · v' + APP_VERSION : '');
    }
    // No «Отключить» when there is nothing to disconnect (panel offline or bridge down),
    // and no «Подключить» while the BLE bridge itself is unreachable.
    $('disconnectBtn').style.display = st.connected ? '' : 'none';
    if (st.connected && !splashPlaying()) playConnectSplash();
    if (st.bridge === false) {
      // BLE-мост мог перезапускаться — быстро проверяем снова, не дожидаясь 5-секундного интервала
      clearTimeout(refreshStatus._retry);
      refreshStatus._retry = setTimeout(refreshStatus, 1200);
    }
  }

  $('disconnectBtn').addEventListener('click', async () => {
    try {
      playDisconnectSplash();
      await api('/api/disconnect', { method: 'POST' });
      toast('Отключено — панель свободна');
      addLog('disconnect');
    } catch (e) { toast(e.message, true); }
    refreshStatus();
  });

  // ---------------------------------------------------------------- power / brightness
  const powerBtn = $('powerBtn');
  powerBtn.addEventListener('click', async () => {
    if (powerBtn.disabled) return;
    const prev = S.on;
    const next = !prev;
    // Update the row immediately; revert only if the server rejects the command.
    S.on = next;
    syncPowerUi();
    applyPreviewBrightness();
    powerBtn.disabled = true;
    try {
      await api('/api/power', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ on: next }),
      });
      addLog('power ' + (next ? 'on' : 'off'));
      pollLive();
    } catch (e) {
      S.on = prev;
      syncPowerUi();
      applyPreviewBrightness();
      toast(e.message, true);
    } finally { powerBtn.disabled = false; }
  });

  const bright = $('bright');
  const globalSpeed = $('globalSpeed');
  function syncSpeedLabel() {
    $('globalSpeedVal').textContent = S.speed;
    const bc = $('brCap'); if (bc) bc.textContent = 'яркость ' + S.bright + ' % · скорость ' + S.speed;
  }
  function syncPowerUi() {
    powerBtn.textContent = S.on ? 'Выключить' : 'Включить';
    powerBtn.classList.toggle('on', S.on);
    const pv = $('powerVal');
    if (pv) pv.textContent = S.on ? 'Включена' : 'Выключена';
  }
  function syncFlipUi() {
    const seg = $('flipSeg');
    if (seg) seg.querySelectorAll('button').forEach((b) => b.classList.toggle('active', (b.dataset.flip === '1') === !!S.flip));
    const fv = $('flipVal');
    // flip=true is the standard mounting (cable on the right, hardware 180°), so it is «Обычная».
    if (fv) fv.textContent = S.flip ? 'Обычная' : '180°';
  }
  function syncHardwareControls() {
    bright.value = S.bright;
    $('brightVal').textContent = S.bright + ' %';
    globalSpeed.value = S.speed;
    syncSpeedLabel();
    syncPowerUi();
    updateRangeFill(bright);
    updateRangeFill(globalSpeed);
    syncFlipUi();
    applyPreviewBrightness();
  }
  async function loadHardwareUi() {
    let speedChanged = false;
    try {
      const st = await api('/api/settings');
      if (st && st.brightness != null) S.bright = Math.max(1, Math.min(100, +st.brightness));
      if (st && typeof st.power === 'boolean') S.on = st.power;
      if (st && typeof st.flip === 'boolean') S.flip = st.flip;
      if (st && st.speed != null) {
        const ns = Math.max(0, Math.min(100, +st.speed));
        speedChanged = ns !== S.speed;
        S.speed = ns;
      }
    } catch (e) { /* keep defaults */ }
    syncHardwareControls();
    if (speedChanged) refreshSpeedPreviews();
  }
  function refreshSpeedPreviews() {
    requestTextPreview(true);
    refreshScenePreviews();
    if (activeSceneId) loadSceneMainPreview(activeSceneId, activeSceneName);
    document.querySelectorAll('.pr-card').forEach((card) => {
      const id = card.dataset.preset;
      if (id && PRESET_UI.meta) syncPresetPreview(id, true);
    });
  }
  globalSpeed.addEventListener('input', () => {
    // During drag only the local number; /api/speed and all previews on release.
    S.speed = +globalSpeed.value;
    syncSpeedLabel();
  });
  globalSpeed.addEventListener('change', async () => {
    S.speed = +globalSpeed.value;
    syncSpeedLabel();
    try {
      await api('/api/speed', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ speed: S.speed }) });
      addLog('speed ' + S.speed);
      refreshSpeedPreviews();
      saveUI();
    } catch (e) { toast(e.message, true); }
  });
  document.querySelectorAll('#flipSeg button').forEach((b) => {
    b.addEventListener('click', async () => {
      const next = b.dataset.flip === '1';
      if (next === !!S.flip) return;
      S.flip = next;
      syncFlipUi();
      try {
        const r = await api('/api/flip', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ flip: S.flip }),
        });
        if (r && typeof r.flip === 'boolean') S.flip = r.flip;
        syncFlipUi();
        addLog('orientation ' + (S.flip ? 'normal' : '180°'));
      } catch (e) { toast(e.message, true); }
    });
  });
  bright.addEventListener('input', () => {
    S.bright = +bright.value;
    $('brightVal').textContent = S.bright + ' %';
    const bc = $('brCap'); if (bc) bc.textContent = 'яркость ' + S.bright + ' %';
    applyPreviewBrightness();
  });
  bright.addEventListener('change', async () => {
    try {
      await api('/api/brightness', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ level: S.bright }),
      });
      addLog('brightness ' + S.bright);
    } catch (e) { toast(e.message, true); }
  });

  // ---------------------------------------------------------------- tabs
  function setPreview(p) {
    S.preview = p;
  }
  document.querySelectorAll('#tabs .tab').forEach((b) => {
    b.addEventListener('click', () => {
      document.querySelectorAll('#tabs .tab').forEach((x) => x.classList.remove('active'));
      b.classList.add('active');
      document.querySelectorAll('.pane').forEach((p) => p.classList.remove('active'));
      $('pane-' + b.dataset.t).classList.add('active');
      if (b.dataset.t === 'text') { requestTextPreview(true); }
      else if (b.dataset.t === 'clock') { setPreview('clock'); loadClockPrefs(); }
      else if (b.dataset.t === 'weather') { S.fxEffect = 'погода'; setPreview('fx'); $('weatherCond').textContent = 'Загрузка…'; loadWeather(); }
      else if (b.dataset.t === 'astro') { S.fxEffect = 'астрономия'; setPreview('fx'); loadAstro(); }
      else if (b.dataset.t === 'eco') { S.fxEffect = 'экология'; setPreview('fx'); loadEco(false); }
      else if (b.dataset.t === 'ha') { setPreview('pixels'); loadHaTab(); }
      else if (b.dataset.t === 'playlist') { setPreview('pixels'); plLoad(); }
      else if (b.dataset.t === 'events') { setPreview('pixels'); evLoad(); }
      else if (b.dataset.t === 'reminders') { setPreview('pixels'); remLoad(); }
      else if (b.dataset.t === 'finance') { setPreview('pixels'); finLoad(); }
      else if (b.dataset.t === 'sleep') { setPreview('pixels'); slLoad(); }
      else if (b.dataset.t === 'alarm') { setPreview('pixels'); alLoad(); }
      else if (b.dataset.t === 'pixels') { setPreview('pixels'); pixGalleryLoad(); }
      else if (b.dataset.t === 'timer') { setPreview('timer'); timerPoll(); }
      else if (b.dataset.t === 'presets') {
        loadPresets();
        presetPoll();
        const act = PRESET_UI.active;
        loadPresetMainPreview(act && act.active ? act.id : (PRESET_UI.mainId || 'busy'));
      }
      else if (b.dataset.t === 'settings') { loadSettings(); loadGateway(); loadWebFlashCatalog(); saveUI(); }
      else if (b.dataset.t === 'scenes') {
        if (activeSceneId) loadSceneMainPreview(activeSceneId, activeSceneName);
        else if (sceneList.length) loadSceneMainPreview(sceneList[0].id, sceneList[0].name);
        else { S.bitmap = null; S.bitmapLabel = 'сцена не выбрана'; setPreview('bitmap'); }
      }
    });
  });

  // ---------------------------------------------------------------- text
  let textPreviewSeq = 0, textPreviewTimer = null;
  let activePanelMode = null;
  function setNowPlaying(label) {
    const el = $('nowPlaying');
    if (el) el.textContent = label ? ('На панели: ' + label) : '';
  }
  function requestTextPreview(now) {
    clearTimeout(textPreviewTimer);
    const go = async (attempt = 0) => {
      const seq = ++textPreviewSeq;
      const effect = S.text.effect || 'auto';
      try {
        const r = await fetch('/api/text/preview', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            text: S.text.text || ' ', color: S.text.color.slice(1), rainbow: !!S.text.rainbow,
            font_path: S.text.font, font_size: S.text.size, effect: effect, speed: S.speed,
            once: !!S.text.once,
          }),
        });
        if (!r.ok) {
          if (r.status === 503 && attempt < 4) textPreviewTimer = setTimeout(() => go(attempt + 1), 600);
          return;
        }
        const mode = r.headers.get('X-Mode') || 'strip';
        const resolvedEffect = r.headers.get('X-Effect') || effect;
        const newFrames = parseInt(r.headers.get('X-Frames') || '1', 10) || 1;
        const rawIv = r.headers.get('X-Interval');
        const newInterval = rawIv !== null && rawIv !== '' ? parseInt(rawIv, 10) : 20;
        const newWidth = parseInt(r.headers.get('X-Text-Width') || '0', 10) || 0;
        const url = URL.createObjectURL(await r.blob());
        const img = new Image();
        img.onload = () => {
          URL.revokeObjectURL(url);
          if (seq !== textPreviewSeq) return;
          const activeTab = document.querySelector('#tabs .tab.active');
          const onTextTab = !activeTab || activeTab.dataset.t === 'text';
          if (mode === 'fx') {
            const prevFrames = S.fxFrames || 1;
            const sameEffect = S.preview === 'fx' && S.fxEffect === resolvedEffect && !S.text.once;
            S.fxSprite = img;
            S.fxFrames = newFrames;
            S.fxEffect = resolvedEffect;
            S.fxInterval = isNaN(newInterval) ? 20 : newInterval;
            S.fxOnce = !!S.text.once;
            fxOnceDone = false;
            if (sameEffect && newFrames > 1) {
              fxFrameIdx = Math.floor((fxFrameIdx / prevFrames) * newFrames) % newFrames;
            } else {
              fxFrameIdx = 0;
              fxAccumMs = 0;
              fxLastTs = performance.now();
            }
            if (onTextTab) S.preview = 'fx';
          } else {
            S.textWidth = newWidth || img.width;
            S.textStrip = img;
            if (onTextTab) S.preview = 'text';
          }
        };
        img.src = url;
      } catch (e) {
        if (attempt < 4) textPreviewTimer = setTimeout(() => go(attempt + 1), 600);
      }
    };
    if (now) go(); else textPreviewTimer = setTimeout(go, 150);
  }

  $('txt').addEventListener('input', (e) => { S.text.text = e.target.value; requestTextPreview(); });
  $('color').addEventListener('input', (e) => { S.text.color = e.target.value; requestTextPreview(); });
  $('rainbow').addEventListener('change', (e) => { S.text.rainbow = e.target.checked; requestTextPreview(true); });
  $('fontSel').addEventListener('change', (e) => { S.text.font = e.target.value; requestTextPreview(true); });
  $('fxSel').addEventListener('change', (e) => {
    S.text.effect = e.target.value;
    fxFrameIdx = 0;
    fxAccumMs = 0;
    fxLastTs = performance.now();
    requestTextPreview(true);
  });
  $('fontSize').addEventListener('input', (e) => { S.text.size = +e.target.value; $('sizeVal').textContent = e.target.value + ' px'; });
  $('fontSize').addEventListener('change', () => requestTextPreview(true));

  function syncLoopSeg() {
    $('loopSeg').querySelectorAll('button').forEach((b) => {
      b.classList.toggle('active', (b.dataset.once === '1') === !!S.text.once);
    });
  }
  $('loopSeg').addEventListener('click', async (e) => {
    const b = e.target.closest('button[data-once]');
    if (!b) return;
    S.text.once = b.dataset.once === '1';
    syncLoopSeg();
    fxFrameIdx = 0; fxAccumMs = 0; fxLastTs = performance.now();
    requestTextPreview(true);
    saveUI();
    if (activePanelMode === 'text' && S.text.text.trim()) {
      await sendCurrentText(S.text.once ? 'Режим: 1 раз' : 'Режим: по кругу');
    }
  });

  async function sendCurrentText(toastMsg) {
    const text = S.text.text;
    if (!text.trim()) { if (toastMsg !== false) toast('Введите текст', true); return; }
    $('showText').disabled = true;
    if (S.text.once && S.preview === 'fx') {
      fxFrameIdx = 0; fxAccumMs = 0; fxLastTs = performance.now();
    }
    try {
      await api('/api/text', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          text,
          color: S.text.color.slice(1),
          speed: S.speed,
          rainbow: S.text.rainbow ? 1 : null,
          font_path: S.text.font,
          font_size: S.text.size,
          effect: S.text.effect,
          once: !!S.text.once,
        }),
      });
      activePanelMode = 'text';
      const suffix = S.text.once ? ' · 1 раз' : '';
      toast(toastMsg || ('Текст отправлен (скорость ' + S.speed + suffix + ')'));
      setNowPlaying('«' + text.slice(0, 24) + '» · скорость ' + S.speed + suffix);
      addLog('text «' + text.slice(0, 30) + '» · speed ' + S.speed + (S.text.once ? ' · once' : '') + (S.text.rainbow ? ' · rainbow' : ''));
    } catch (e) { toast(e.message, true); }
    finally { $('showText').disabled = false; }
  }

  $('showText').addEventListener('click', () => sendCurrentText());

  // ---------------------------------------------------------------- status presets
  const STATUS_PRESETS = {
    busy: { text: 'ЗАНЯТО', color: '#ff453a' },
    call: { text: 'СОЗВОН', color: '#ffd60a' },
    free: { text: 'СВОБОДЕН', color: '#00ff88' },
  };
  $('statusPresets').addEventListener('click', async (e) => {
    const b = e.target.closest('button[data-preset]');
    if (!b) return;
    const p = STATUS_PRESETS[b.dataset.preset];
    if (!p) return;
    document.querySelectorAll('#statusPresets .status-btn').forEach((x) => x.classList.toggle('active', x === b));
    S.text.text = p.text;
    S.text.color = p.color;
    $('txt').value = p.text;
    $('color').value = p.color;
    requestTextPreview(true);
    await sendCurrentText('Статус: ' + b.textContent.trim());
    saveUI();
  });

  // ---------------------------------------------------------------- clock
  const clockState = { style: 'minimal', previewImg: null, styles: [], timer: null };
  function clockPreviewUrl(id) {
    const color = $('clockColor').value.slice(1);
    const lang = (window.kledGetLang && window.kledGetLang()) || 'en';
    return '/api/clocks/' + id + '/preview?color=' + color + '&h24=' + ($('clockH24').checked ? 'true' : 'false') + '&lang=' + lang + '&t=' + Date.now();
  }
  function refreshClockPreviews() {
    document.querySelectorAll('#clockStyles .clock-item').forEach((b) => {
      const img = b.querySelector('img');
      if (img) img.src = clockPreviewUrl(b.dataset.id);
    });
  }
  function fetchClockMain() {
    if (clockState.styles.length && !clockState.styles.some((c) => c.id === clockState.style)) {
      clockState.style = 'minimal';
    }
    const im = new Image();
    im.onload = () => { S.clockPreviewImg = im; };
    im.src = clockPreviewUrl(clockState.style);
  }
  async function loadClocks() {
    const box = $('clockStyles');
    let list;
    try { list = await api('/api/clocks'); } catch (e) { box.textContent = e.message; return; }
    clockState.styles = list;
    if (!list.some((c) => c.id === clockState.style)) clockState.style = 'minimal';
    box.innerHTML = '';
    list.forEach((c) => {
      const b = document.createElement('button');
      b.className = 'clock-item' + (c.id === clockState.style ? ' active' : '');
      b.dataset.id = c.id;
      const img = new Image(); img.alt = ''; img.src = clockPreviewUrl(c.id);
      const pv = document.createElement('span'); pv.className = 'clock-preview'; pv.appendChild(img);
      const txt = document.createElement('span'); txt.className = 'clock-meta';
      const cn = document.createElement('div'); cn.className = 'cn'; cn.textContent = c.name;
      const cd = document.createElement('div'); cd.className = 'cd'; cd.textContent = c.desc;
      txt.appendChild(cn); txt.appendChild(cd);
      b.appendChild(pv); b.appendChild(txt);
      b.addEventListener('click', () => {
        clockState.style = c.id;
        document.querySelectorAll('#clockStyles .clock-item').forEach((x) => x.classList.toggle('active', x === b));
        fetchClockMain();
        setPreview('clock');
        saveUI();
        saveClockPrefs(false);
      });
      box.appendChild(b);
    });
  }
  function updateClockPreviewLoop() {
    if (clockState.timer) clearInterval(clockState.timer);
    clockState.timer = setInterval(() => {
      const active = document.querySelector('#tabs .tab.active');
      if (active && active.dataset.t === 'clock') { refreshClockPreviews(); fetchClockMain(); }
    }, 1000);
  }
  let clockPrefsSeq = 0, clockPrefsTimer = null;
  async function loadClockPrefs() {
    try {
      const st = await api('/api/clock/status');
      if (st && typeof st === 'object') {
        if (st.style && (!clockState.styles.length || clockState.styles.some((c) => c.id === st.style))) {
          clockState.style = st.style;
        }
        if (st.color) $('clockColor').value = '#' + String(st.color).replace('#', '');
        if (typeof st.h24 === 'boolean') $('clockH24').checked = st.h24;
        S.clock.color = $('clockColor').value;
        document.querySelectorAll('#clockStyles .clock-item').forEach((x) => x.classList.toggle('active', x.dataset.id === clockState.style));
        refreshClockPreviews();
        fetchClockMain();
      }
    } catch (e) { /* keep local */ }
  }
  async function saveClockPrefs(immediate) {
    clearTimeout(clockPrefsTimer);
    const go = async () => {
      const seq = ++clockPrefsSeq;
      try {
        const r = await api('/api/clock/prefs', {
          method: 'PUT', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ style: clockState.style, color: $('clockColor').value.slice(1), h24: $('clockH24').checked }),
        });
        if (seq === clockPrefsSeq && r && r.color) {
          S.clock.color = '#' + r.color;
          addLog('clock prefs ' + r.style + ' · #' + r.color);
          pollLive();
        }
      } catch (e) { /* ignore */ }
    };
    if (immediate) await go(); else clockPrefsTimer = setTimeout(go, 80);
  }
  $('clockColor').addEventListener('input', () => { S.clock.color = $('clockColor').value; refreshClockPreviews(); fetchClockMain(); });
  $('clockColor').addEventListener('change', () => saveClockPrefs(false));
  $('clockH24').addEventListener('change', () => { refreshClockPreviews(); fetchClockMain(); saveClockPrefs(false); });
  $('startClock').addEventListener('click', async () => {
    try {
      const r = await api('/api/clock', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ style: clockState.style, color: $('clockColor').value.slice(1), h24: $('clockH24').checked }),
      });
      activePanelMode = 'clock';
      setNowPlaying('часы (' + clockState.style + ')');
      if (r.pending) toast('Панель не подключена — часы запустятся после подключения', true);
      else toast('Часы запущены');
      addLog('clock ' + clockState.style + ' · ' + $('clockColor').value); refreshModeStatus(); pollLive();
    } catch (e) { toast(e.message, true); }
  });
  $('stopClock').addEventListener('click', async () => {
    try {
      await api('/api/clock/stop', { method: 'POST' });
      if (activePanelMode === 'clock') activePanelMode = null;
      toast('Часы остановлены');
      addLog('clock stop'); refreshModeStatus();
    } catch (e) { toast(e.message, true); }
  });

  // ---------------------------------------------------------------- timer
  const TIMER = { status: { running: false, paused: false, fired: false, remaining: 0, duration: 0, color: 'ff453a' }, previewImg: null, idleImg: null };
  function fmtClock(sec) {
    sec = Math.max(0, Math.round(sec));
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    const p2 = (n) => String(n).padStart(2, '0');
    return h ? (h + ':' + p2(m) + ':' + p2(s)) : (p2(m) + ':' + p2(s));
  }
  function timerInputSeconds() {
    return (parseInt($('tHours').value || '0', 10) || 0) * 3600 + (parseInt($('tMinutes').value || '0', 10) || 0) * 60 + (parseInt($('tSeconds').value || '0', 10) || 0);
  }
  function setTimerInputs(sec) {
    sec = Math.max(0, Math.floor(sec));
    $('tHours').value = Math.floor(sec / 3600);
    $('tMinutes').value = Math.floor((sec % 3600) / 60);
    $('tSeconds').value = sec % 60;
  }
  function fetchTimerPreview() {
    const st = TIMER.status;
    const color = (st.running || st.paused || st.fired) && st.color ? st.color : $('tColor').value.slice(1);
    let url;
    if (st.running) {
      url = '/api/timer/preview?kind=running&seconds=' + st.remaining + '&duration=' + Math.max(1, st.duration) + '&color=' + color + '&t=' + Date.now();
    } else if (st.paused) {
      url = '/api/timer/preview?kind=running&seconds=' + st.remaining + '&duration=' + Math.max(1, st.duration) + '&color=' + color + '&t=' + Date.now();
    } else if (st.fired) {
      const on = Math.floor(Date.now() / 250) % 2 === 0 ? 1 : 0;
      url = '/api/timer/preview?kind=fired&blink=' + on + '&color=' + color + '&t=' + Date.now();
    } else {
      const sec = timerInputSeconds();
      url = '/api/timer/preview?kind=running&seconds=' + sec + '&duration=' + Math.max(1, sec) + '&color=' + color + '&t=' + Date.now();
    }
    const im = new Image();
    im.onload = () => { TIMER.previewImg = im; };
    im.src = url;
  }
  function drawTimerFrame() {
    octx.fillStyle = '#000';
    octx.fillRect(0, 0, W, H);
    if (TIMER.previewImg) {
      octx.imageSmoothingEnabled = false;
      octx.drawImage(TIMER.previewImg, 0, 0, W, H);
    }
    const st = TIMER.status;
    let label;
    if (st.fired) label = 'таймер · 00:00';
    else if (st.running) label = 'таймер · ' + fmtClock(st.remaining);
    else if (st.paused) label = 'таймер · пауза ' + fmtClock(st.remaining);
    else label = 'таймер · ' + fmtClock(timerInputSeconds());
    return { label: label };
  }
  function updateTimerHero() {
    const st = TIMER.status;
    let big, kind;
    if (st.fired) { big = '00:00'; kind = 'ТАЙМЕР · СИГНАЛ'; }
    else if (st.running || st.paused) { big = fmtClock(st.remaining); kind = 'ТАЙМЕР'; }
    else { big = fmtClock(timerInputSeconds()); kind = 'ТАЙМЕР'; }
    if ($('timerBig')) $('timerBig').textContent = big;
    if ($('timerKind')) $('timerKind').textContent = kind;
    const hero = $('timerHero');
    if (hero) {
      hero.classList.toggle('active', !!st.running && !st.paused);
      hero.classList.toggle('paused', !!st.paused);
      hero.classList.toggle('fired', !!st.fired);
    }
    const activeSec = (st.running || st.paused) ? (st.duration || timerInputSeconds()) : timerInputSeconds();
    document.querySelectorAll('#timerPresets button[data-s]').forEach((b) => {
      b.classList.toggle('active', +b.dataset.s === activeSec);
    });
    const bar = $('timerBar');
    if (bar) {
      const col = st.fired ? '#FF6259' : ((st.running || st.paused) && st.color ? '#' + st.color : $('tColor').value);
      bar.style.background = col;
    }
  }
  async function timerPoll() {
    try { TIMER.status = await api('/api/timer'); } catch (e) { return; }
    const st = TIMER.status;
    $('timerStart').disabled = st.running || st.paused;
    $('timerPause').disabled = !(st.running || st.paused);
    $('timerPause').textContent = st.paused ? 'Продолжить' : 'Пауза';
    $('timerStop').disabled = !(st.running || st.paused || st.fired);
    if (st.fired) {
      const left = Math.max(0, Math.ceil(st.fired_left || 0));
      $('timerStatus').textContent = 'Время вышло · возврат к прежнему режиму через ' + left + ' с';
      $('timerBar').style.width = '0%';
    } else if (st.running) {
      $('timerStatus').textContent = 'Осталось ' + fmtClock(st.remaining);
      $('timerBar').style.width = (Math.max(0, Math.min(1, st.remaining / Math.max(1, st.duration))) * 100) + '%';
    } else if (st.paused) {
      $('timerStatus').textContent = 'Пауза · осталось ' + fmtClock(st.remaining);
      $('timerBar').style.width = (Math.max(0, Math.min(1, st.remaining / Math.max(1, st.duration))) * 100) + '%';
    } else {
      $('timerStatus').textContent = 'Не запущен';
      $('timerBar').style.width = '0%';
    }
    updateTimerHero();
    const active = document.querySelector('#tabs .tab.active');
    if (active && active.dataset.t === 'timer') fetchTimerPreview();
  }
  $('timerPresets').addEventListener('click', (e) => {
    const b = e.target.closest('button[data-s]');
    if (!b) return;
    setTimerInputs(+b.dataset.s);
    updateTimerHero();
    if (!TIMER.status.running && !TIMER.status.paused) { TIMER.status = Object.assign({}, TIMER.status, { remaining: 0, duration: 0 }); fetchTimerPreview(); }
  });
  ['tHours', 'tMinutes', 'tSeconds'].forEach((id) => $(id).addEventListener('input', () => {
    updateTimerHero();
    if (!TIMER.status.running && !TIMER.status.paused) fetchTimerPreview();
  }));
  $('tColor').addEventListener('input', () => { updateTimerHero(); fetchTimerPreview(); });
  $('timerStart').addEventListener('click', async () => {
    let sec = timerInputSeconds();
    if (sec < 1) { toast('Выберите длительность', true); return; }
    try {
      const r = await api('/api/timer', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ seconds: sec, color: $('tColor').value.slice(1) }),
      });
      TIMER.status = r.status;
      activePanelMode = 'timer';
      setNowPlaying('таймер ' + fmtClock(sec));
      toast(r.pushed ? 'Таймер запущен' : 'Таймер запущен — панель не подключена, отправится при подключении');
      addLog('timer ' + fmtClock(sec));
      timerPoll();
    } catch (e) { toast(e.message, true); }
  });
  $('timerPause').addEventListener('click', async () => {
    try {
      const path = TIMER.status.paused ? '/api/timer/resume' : '/api/timer/pause';
      const r = await api(path, { method: 'POST' });
      TIMER.status = r.status;
      timerPoll();
    } catch (e) { toast(e.message, true); }
  });
  $('timerStop').addEventListener('click', async () => {
    try {
      await api('/api/timer/stop', { method: 'POST' });
      TIMER.status = { running: false, paused: false, fired: false, remaining: 0, duration: 0, color: 'ff453a' };
      toast('Таймер сброшен');
      addLog('timer stop');
      timerPoll();
      saveUI();
    } catch (e) { toast(e.message, true); }
  });

  // ---------------------------------------------------------------- unified font catalog
  let UNIFIED_FONTS = [
    { id: 'pixel', name: 'Пиксельный' },
  ];
  function fillFontSelect(sel, fonts, current) {
    if (!sel) return;
    const list = (fonts && fonts.length) ? fonts : UNIFIED_FONTS;
    const cur = list.some((f) => f.id === current) ? current : 'pixel';
    sel.innerHTML = list.map((f) =>
      '<option value="' + f.id + '"' + (f.id === cur ? ' selected' : '') + '>' +
      String(f.name || f.label || f.id).replace(/&/g, '&amp;').replace(/</g, '&lt;') + '</option>'
    ).join('');
    sel.value = cur;
  }
  async function loadUnifiedFonts() {
    try {
      const r = await api('/api/fonts');
      if (r && Array.isArray(r.fonts) && r.fonts.length) UNIFIED_FONTS = r.fonts;
    } catch (e) { /* keep bundled fallback */ }
    fillFontSelect($('fontSel'), UNIFIED_FONTS, S.text.font || 'pixel');
    S.text.font = $('fontSel').value;
    if ($('prFont')) fillFontSelect($('prFont'), UNIFIED_FONTS, PRESET_UI.font || 'pixel');
    if ($('evFont')) fillFontSelect($('evFont'), EV_UI.fonts.length ? EV_UI.fonts : UNIFIED_FONTS, EV_UI.font || 'pixel');
    if ($('remFont')) fillFontSelect($('remFont'), REM_UI.fonts.length ? REM_UI.fonts : UNIFIED_FONTS, REM_UI.font || 'pixel');
  }

  // ---------------------------------------------------------------- presets
  const PRESET_UI = { meta: null, config: {}, font: 'pixel', active: null, loaded: false, previewTimers: {}, saveTimers: {}, started: false };
  const PRESET_FINISH_LABELS = { free: 'СВОБОДЕН', prev: 'прежний режим', off: 'экран выключен' };
  function presetCfg(id) {
    if (!PRESET_UI.config[id]) PRESET_UI.config[id] = { animation: 'static', font: PRESET_UI.font || 'pixel', duration_min: 25, on_finish: 'free', text: 'ЗАНЯТ' };
    return PRESET_UI.config[id];
  }
  function presetMeta(id) {
    return PRESET_UI.meta ? PRESET_UI.meta.presets.find((p) => p.id === id) : null;
  }
  function presetDefaultText() {
    return (window.tr ? window.tr('ЗАНЯТ') : 'ЗАНЯТ');
  }
  function presetPreviewUrl(id, cfg) {
    const q = new URLSearchParams({
      animation: cfg.animation || 'static',
      speed: String(S.speed),
      font: PRESET_UI.font || cfg.font || 'pixel',
      lang: uiLang(),
      t: String(Date.now()),
    });
    if (id === 'busy_timer') { q.set('duration_min', String(cfg.duration_min || 25)); q.set('text', cfg.text || presetDefaultText()); }
    return '/api/presets/' + encodeURIComponent(id) + '/preview?' + q.toString();
  }
  function presetOnTab() {
    const a = document.querySelector('#tabs .tab.active');
    return !!a && a.dataset.t === 'presets';
  }
  function presetPreviewSpriteUrl(id, cfg) {
    const q = new URLSearchParams({
      animation: cfg.animation || 'static',
      speed: String(S.speed),
      font: PRESET_UI.font || cfg.font || 'pixel',
      lang: uiLang(),
      t: String(Date.now()),
    });
    if (id === 'busy_timer') {
      q.set('duration_min', String(cfg.duration_min || 25));
      q.set('text', cfg.text || presetDefaultText());
    }
    return '/api/presets/' + encodeURIComponent(id) + '/sprite?' + q.toString();
  }
  async function loadPresetMainPreview(id) {
    if (!id || !PRESET_UI.meta) return;
    const meta = presetMeta(id);
    if (!meta) return;
    const cfg = presetCfg(id);
    PRESET_UI.mainId = id;
    try {
      const r = await fetch(presetPreviewSpriteUrl(id, cfg));
      if (!r.ok) return;
      const n = parseInt(r.headers.get('X-Frames') || '1', 10) || 1;
      const rawIv = r.headers.get('X-Interval');
      const iv = rawIv !== null && rawIv !== '' ? parseInt(rawIv, 10) : 50;
      const url = URL.createObjectURL(await r.blob());
      const img = new Image();
      img.onload = () => {
        URL.revokeObjectURL(url);
        if (PRESET_UI.mainId !== id) return;
        S.fxSprite = img;
        S.fxFrames = n;
        S.fxInterval = isNaN(iv) ? 50 : iv;
        S.fxOnce = false;
        S.fxEffect = 'пресет «' + (meta.name || id) + '»';
        fxFrameIdx = 0;
        fxAccumMs = 0;
        fxLastTs = performance.now();
        if (presetOnTab()) S.preview = 'fx';
      };
      img.src = url;
    } catch (e) { /* ignore */ }
  }
  function syncPresetPreview(id, now) {
    clearTimeout(PRESET_UI.previewTimers[id]);
    const run = () => {
      const card = document.querySelector('.pr-card[data-preset="' + id + '"]');
      const img = card && card.querySelector('.pr-led-img');
      const cfg = presetCfg(id);
      if (img) img.src = presetPreviewUrl(id, cfg);
      const active = PRESET_UI.active;
      const isPanelPreset = active && active.active && active.id === id;
      if (presetOnTab() && (PRESET_UI.mainId === id || isPanelPreset)) loadPresetMainPreview(id);
    };
    if (now) run(); else PRESET_UI.previewTimers[id] = setTimeout(run, 180);
  }
  function savePresetConfig(id, delayed) {
    clearTimeout(PRESET_UI.saveTimers[id]);
    const run = async () => {
      const cfg = presetCfg(id);
      const body = { id, animation: cfg.animation, font: PRESET_UI.font || 'pixel' };
      if (id === 'busy_timer') { body.duration_min = cfg.duration_min; body.on_finish = cfg.on_finish; body.text = cfg.text || presetDefaultText(); }
      try { await api('/api/presets/config', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }); }
      catch (e) { /* keep UI responsive; error will surface on start */ }
    };
    if (delayed) PRESET_UI.saveTimers[id] = setTimeout(run, 220); else run();
  }
  function escAttr(v) {
    return String(v == null ? '' : v).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }
  function buildPresetCards() {
    const wrap = $('presetsWrap');
    if (!wrap || !PRESET_UI.meta) return;
    wrap.innerHTML = '';
    PRESET_UI.meta.presets.forEach((d) => {
      const cfg = presetCfg(d.id);
      const card = document.createElement('article');
      card.className = 'pr-card' + (d.id === 'busy_timer' ? ' pr-timed' : '');
      card.dataset.preset = d.id;
      card.style.setProperty('--c', '#' + d.color);
      const animList = d.animations || PRESET_UI.meta.animations;
      const animButtons = (target) => animList.map((a) =>
        '<button type="button" class="pr-anim' + (cfg.animation === a.id ? ' on' : '') + '" data-anim="' + a.id + '"' +
        (target ? ' data-target="' + target + '"' : '') + '>' + a.name + '</button>').join('');

      if (d.id !== 'busy_timer') {
        card.innerHTML =
          '<div class="pr-head"><span class="pr-dot"></span><div><h3>' + d.name + '</h3><p>' + d.desc + '</p></div><span class="pr-state">выкл</span></div>' +
          '<div class="pr-led"><img class="pr-led-img" alt="Превью ' + d.name + '"></div>' +
          '<div class="pr-controls">' +
            '<div class="pr-label"><span>Анимация</span></div>' +
            '<div class="pr-anims">' + animButtons('') + '</div>' +
            '<button type="button" class="pr-btn primary pr-power">Включить</button>' +
          '</div>';
      } else {
        const finishOpts = PRESET_UI.meta.finish_options.map((f) =>
          '<option value="' + f.id + '"' + (cfg.on_finish === f.id ? ' selected' : '') + '>' + f.name + '</option>').join('');
        const durationChips = [15, 25, 45, 60].map((m) =>
          '<button type="button" class="pr-preset' + (+cfg.duration_min === m ? ' on' : '') + '" data-min="' + m + '">' + m + ' мин</button>').join('');
        const maxChars = d.max_chars || 9;
        card.innerHTML =
          '<div class="pr-timed-grid">' +
            '<div class="pr-timed-left">' +
              '<div class="pr-head"><span class="pr-dot"></span><div><h3>' + d.name + '</h3><p>' + d.desc + '</p></div><span class="pr-state">выкл</span></div>' +
              '<div class="pr-led"><img class="pr-led-img" alt="Превью ' + d.name + '"></div>' +
              '<div class="pr-label"><span>Анимация статуса</span></div>' +
              '<div class="pr-anims" style="margin-top:5px">' + animButtons('top') + '</div>' +
            '</div>' +
            '<div class="pr-timed-right">' +
              '<div><div class="pr-sub">На сколько занят</div><div class="pr-presets pr-durations">' + durationChips +
                '<label class="pr-custom">своё <input class="pr-custom-min" type="number" min="1" max="600" value="' + (+cfg.duration_min) + '" aria-label="Свои минуты"> мин</label></div></div>' +
              '<div><div class="pr-sub pr-text-head"><span>Текст статуса</span><span class="pr-counter"><span class="pr-text-count">' + String(cfg.text || presetDefaultText()).length + '</span> / ' + maxChars + '</span></div>' +
                '<input class="pr-text" type="text" maxlength="' + maxChars + '" value="' + escAttr(cfg.text || presetDefaultText()) + '" placeholder="ЗАНЯТ" autocomplete="off" aria-label="Текст статуса ПОМОДОРО"></div>' +
              '<div><div class="pr-sub">По окончании</div><select class="pr-select pr-finish">' + finishOpts + '</select></div>' +
              '<div class="pr-timed-actions">' +
                '<button type="button" class="pr-btn primary pr-start-timed">Занят на ' + (+cfg.duration_min) + ' мин</button>' +
                '<div class="pr-remaining">До конца: <b>—</b></div>' +
              '</div>' +
            '</div>' +
          '</div>';
      }
      wrap.appendChild(card);

      // animation buttons
      card.querySelectorAll('.pr-anim').forEach((b) => b.addEventListener('click', () => {
        card.querySelectorAll('.pr-anim').forEach((x) => x.classList.toggle('on', x === b));
        cfg.animation = b.dataset.anim;
        syncPresetPreview(d.id, false);
        savePresetConfig(d.id, true);
      }));
      if (d.id !== 'busy_timer') {
        const power = card.querySelector('.pr-power');
        power.addEventListener('click', () => presetToggle(d.id));
      } else {
        const durations = card.querySelector('.pr-durations');
        const custom = card.querySelector('.pr-custom-min');
        const startBtn = card.querySelector('.pr-start-timed');
        const maxChars = d.max_chars || 9;
        const syncDuration = () => {
          let m = parseInt(custom.value || '25', 10);
          if (!Number.isFinite(m) || m < 1) m = 1;
          if (m > 600) m = 600;
          custom.value = m;
          cfg.duration_min = m;
          durations.querySelectorAll('.pr-preset').forEach((b) => b.classList.toggle('on', +b.dataset.min === m));
          const activeHere = PRESET_UI.active && PRESET_UI.active.active && PRESET_UI.active.id === 'busy_timer';
          if (!activeHere) startBtn.textContent = 'Занят на ' + m + ' мин';
          syncPresetPreview(d.id, false);
          savePresetConfig(d.id, true);
        };
        durations.querySelectorAll('.pr-preset').forEach((b) => b.addEventListener('click', () => { custom.value = b.dataset.min; syncDuration(); }));
        custom.addEventListener('input', syncDuration);
        const textInput = card.querySelector('.pr-text');
        const textCount = card.querySelector('.pr-text-count');
        if (textInput) {
          textInput.addEventListener('input', () => {
            if (textInput.value.length > maxChars) textInput.value = textInput.value.slice(0, maxChars);
            if (textCount) textCount.textContent = textInput.value.length;
            cfg.text = textInput.value.trim() || presetDefaultText();
            syncPresetPreview(d.id, false);
            savePresetConfig(d.id, true);
          });
          textInput.addEventListener('blur', () => {
            const t = textInput.value.trim();
            if (!t) { const dft = presetDefaultText(); textInput.value = dft; cfg.text = dft; if (textCount) textCount.textContent = '5'; syncPresetPreview(d.id, false); savePresetConfig(d.id, false); }
            else if (t !== textInput.value) { textInput.value = t; }
          });
        }
        card.querySelector('.pr-finish').addEventListener('change', (e) => {
          cfg.on_finish = e.target.value;
          savePresetConfig(d.id, true);
        });
        startBtn.addEventListener('click', () => presetToggle(d.id));
      }
      syncPresetPreview(d.id, true);
    });
  }
  async function loadPresets() {
    if (PRESET_UI.loaded && PRESET_UI.lang === uiLang()) { presetPoll(); return; }
    PRESET_UI.lang = uiLang();
    try {
      const meta = await api('/api/presets');
      PRESET_UI.meta = meta;
      if (Array.isArray(meta.fonts) && meta.fonts.length) UNIFIED_FONTS = meta.fonts;
      PRESET_UI.font = meta.font || 'pixel';
      fillFontSelect($('prFont'), UNIFIED_FONTS, PRESET_UI.font);
      meta.presets.forEach((p) => { const c = Object.assign({ animation: 'static', font: PRESET_UI.font, duration_min: 25, on_finish: 'free', text: 'ЗАНЯТ' }, p.config || {}); delete c.speed; PRESET_UI.config[p.id] = c; });
      Object.keys(PRESET_UI.config).forEach((pid) => {
        const c = PRESET_UI.config[pid];
        if (pid === 'busy_timer' && (!c.text || c.text === 'ЗАНЯТ' || c.text === 'BUSY')) c.text = presetDefaultText();
      });
      PRESET_UI.loaded = true;
      buildPresetCards();
      presetPoll();
    } catch (e) { $('presetsWrap').textContent = 'Не удалось загрузить пресеты: ' + e.message; }
  }
  if ($('prFont')) {
    $('prFont').addEventListener('change', async () => {
      PRESET_UI.font = $('prFont').value || 'pixel';
      Object.keys(PRESET_UI.config).forEach((pid) => { PRESET_UI.config[pid].font = PRESET_UI.font; syncPresetPreview(pid, true); });
      try {
        await api('/api/presets/config', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id: '*', font: PRESET_UI.font }) });
        pollLive();
      } catch (e) { toast(e.message, true); }
    });
  }
  async function presetToggle(id) {
    const active = PRESET_UI.active;
    const isActive = active && active.active && active.id === id;
    const card = document.querySelector('.pr-card[data-preset="' + id + '"]');
    const meta = presetMeta(id);
    try {
      if (isActive) {
        const r = await api('/api/presets/stop', { method: 'POST' });
        toast(r.restored ? 'Пресет выключен — прежний режим возвращён' : 'Пресет выключен');
        addLog('preset stop ' + id);
        if (activePanelMode === 'preset') activePanelMode = null;
      } else {
        const cfg = presetCfg(id);
        const body = { id, animation: cfg.animation, font: PRESET_UI.font || 'pixel' };
        if (id === 'busy_timer') { body.duration_min = cfg.duration_min; body.on_finish = cfg.on_finish; body.text = cfg.text || 'ЗАНЯТ'; }
        if (card) card.querySelectorAll('.pr-btn').forEach((b) => { b.disabled = true; });
        const r = await api('/api/presets/start', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
        activePanelMode = 'preset';
        if (r.pending) toast((meta ? meta.name : id) + ' включён — панель не подключена, отправится при подключении', true);
        else toast('Пресет «' + (meta ? meta.name : id) + '» включён');
        addLog('preset ' + id + (id === 'busy_timer' ? ' ' + cfg.duration_min + ' мин' : ''));
      }
    } catch (e) { toast(e.message, true); }
    finally { if (card) card.querySelectorAll('.pr-btn').forEach((b) => { b.disabled = false; }); }
    await presetPoll();
  }
  function fmtPresetSec(sec) {
    sec = Math.max(0, Math.round(sec));
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    const p2 = (n) => String(n).padStart(2, '0');
    return h ? (h + ':' + p2(m) + ':' + p2(s)) : (p2(m) + ':' + p2(s));
  }
  async function presetPoll() {
    if (!PRESET_UI.meta) return;
    let st;
    try { st = await api('/api/presets/state'); } catch (e) { return; }
    PRESET_UI.active = st;
    const active = !!st.active;
    document.querySelectorAll('.pr-card').forEach((card) => {
      const id = card.dataset.preset;
      const on = active && st.id === id;
      card.classList.toggle('is-on', on);
      const badge = card.querySelector('.pr-state');
      if (badge) badge.textContent = on ? 'на панели' : 'выкл';
      const power = card.querySelector('.pr-power');
      if (power) power.textContent = on ? 'Стоп' : 'Включить';
    });
    const timedCard = document.querySelector('.pr-card[data-preset="busy_timer"]');
    if (timedCard) {
      const startBtn = timedCard.querySelector('.pr-start-timed');
      const rem = timedCard.querySelector('.pr-remaining');
      const cfg = presetCfg('busy_timer');
      const on = active && st.id === 'busy_timer';
      if (startBtn) startBtn.textContent = on ? 'Стоп' : ('Занят на ' + (+cfg.duration_min) + ' мин');
      if (rem) {
        if (on) {
          if (st.fired) {
            const left = Math.max(0, Math.ceil(st.fired_left || 0));
            rem.innerHTML = '00:00 · сигнал · возврат через <b>' + left + ' с</b>';
          } else {
            rem.innerHTML = 'До конца: <b>' + fmtPresetSec(st.remaining || 0) + '</b>';
          }
        } else {
          rem.innerHTML = 'До конца: <b>—</b>';
        }
      }
    }
    if (presetOnTab()) {
      const want = active ? st.id : (PRESET_UI.mainId || 'busy');
      if (want && PRESET_UI.mainId !== want) loadPresetMainPreview(want);
    }
    if (active) {
      const meta = presetMeta(st.id);
      const name = meta ? meta.name : st.id;
      activePanelMode = 'preset';
      if (st.id === 'busy_timer' && st.fired) setNowPlaying('пресет «' + name + '» · 00:00');
      else if (st.id === 'busy_timer') setNowPlaying('пресет «' + name + '» · ' + fmtPresetSec(st.remaining || 0));
      else setNowPlaying('пресет «' + name + '»');
    }
  }

  // ---------------------------------------------------------------- scenes
  let sceneList = [];
  let activeSceneId = null, activeSceneName = '';
  function scenePreviewUrl(id) {
    const sp = S.speed;
    return '/api/scenes/' + encodeURIComponent(id) + '/preview?speed=' + sp + '&t=' + Date.now();
  }
  async function loadSceneMainPreview(id, name) {
    const sp = S.speed;
    try {
      const r = await fetch('/api/scenes/' + encodeURIComponent(id) + '/sprite?speed=' + sp);
      if (!r.ok) return;
      const n = parseInt(r.headers.get('X-Frames') || '1', 10) || 1;
      const rawIv = r.headers.get('X-Interval');
      const iv = rawIv !== null && rawIv !== '' ? parseInt(rawIv, 10) : 20;
      const url = URL.createObjectURL(await r.blob());
      const img = new Image();
      img.onload = () => {
        URL.revokeObjectURL(url);
        const activeTab = document.querySelector('#tabs .tab.active');
        S.fxSprite = img;
        S.fxFrames = n;
        S.fxInterval = isNaN(iv) ? 20 : iv;
        S.fxOnce = false;
        S.fxEffect = 'сцена «' + (name || id) + '»';
        fxFrameIdx = 0;
        fxAccumMs = 0;
        fxLastTs = performance.now();
        if (activeTab && activeTab.dataset.t === 'scenes') S.preview = 'fx';
      };
      img.src = url;
    } catch (e) { /* ignore */ }
  }
  async function pushActiveScene(showToast) {
    if (!activeSceneId) return;
    const sp = S.speed;
    loadSceneMainPreview(activeSceneId, activeSceneName);
    try {
      await api('/api/scene', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: activeSceneId, speed: sp }),
      });
      activePanelMode = 'scene';
      if (showToast) toast('Сцена «' + activeSceneName + '» · скорость ' + sp);
      setNowPlaying('сцена «' + activeSceneName + '» · скорость ' + sp);
      addLog('scene ' + activeSceneId + ' · speed ' + sp);
    } catch (e) { toast(e.message, true); }
  }
  function refreshScenePreviews() {
    document.querySelectorAll('#scenes .scene').forEach((b) => {
      const img = b.querySelector('img');
      if (img) img.src = scenePreviewUrl(b.dataset.id);
    });
  }
  async function loadScenes() {
    const box = $('scenes');
    box.innerHTML = '';
    let list;
    try { list = await api('/api/scenes'); } catch (e) { box.textContent = e.message; return; }
    sceneList = list;
    const groups = [];
    list.forEach((sc) => {
      const cat = sc.cat || 'Анимации';
      let g = groups.find((x) => x.cat === cat);
      if (!g) { g = { cat, items: [] }; groups.push(g); }
      g.items.push(sc);
    });
    groups.forEach((g) => {
      const wrap = document.createElement('div');
      wrap.className = 'scene-group';
      const title = document.createElement('div');
      title.className = 'scene-group-title';
      title.textContent = g.cat;
      wrap.appendChild(title);
      const grid = document.createElement('div');
      grid.className = 'scenes';
      g.items.forEach((sc) => {
        const b = document.createElement('button');
        b.className = 'scene';
        b.dataset.id = sc.id;
        const img = new Image();
        img.src = scenePreviewUrl(sc.id);
        img.alt = '';
        const pv = document.createElement('span');
        pv.className = 'scene-preview';
        pv.appendChild(img);
        const txt = document.createElement('span');
        txt.className = 'scene-meta';
        const nm = document.createElement('span');
        nm.className = 'scene-name';
        nm.textContent = sc.name;
        const ds = document.createElement('span');
        ds.className = 'sdesc';
        ds.textContent = sc.desc || '';
        txt.appendChild(nm); txt.appendChild(ds);
        b.appendChild(pv); b.appendChild(txt);
        b.addEventListener('click', async () => {
          activeSceneId = sc.id;
          activeSceneName = sc.name;
          document.querySelectorAll('#scenes .scene').forEach((x) => x.classList.toggle('active', x === b));
          await pushActiveScene(true);
        });
        grid.appendChild(b);
      });
      wrap.appendChild(grid);
      box.appendChild(wrap);
    });
    const activeTab = document.querySelector('#tabs .tab.active');
    if (activeTab && activeTab.dataset.t === 'scenes' && !activeSceneId && sceneList.length) {
      loadSceneMainPreview(sceneList[0].id, sceneList[0].name);
    }
  }
  // ---------------------------------------------------------------- pixels
  // The editor uses the same shared color control/palette as the rest of the UI
  // (input#pixColor + data-kcp-color), so colors, order, locale and keyboard behavior stay in sync.
  const pixColorInput = $('pixColor');
  let pixActiveColor = normColorHex(pixColorInput ? pixColorInput.value : '', '#00ff88');
  if (pixColorInput) {
    const onPixColor = () => {
      pixActiveColor = normColorHex(pixColorInput.value, '#00ff88');
      if ($('pixEraser')) $('pixEraser').checked = false;
    };
    pixColorInput.addEventListener('input', onPixColor);
    pixColorInput.addEventListener('change', onPixColor);
  }
  const PIX_GAL = { items: [], currentId: null, loaded: false };

  const pixEdit = $('pixEdit');
  const pctx = pixEdit.getContext('2d');
  let hoverCell = null;
  function drawEditor() {
    pctx.clearRect(0, 0, pixEdit.width, pixEdit.height);
    for (let y = 0; y < H; y++) {
      for (let x = 0; x < W; x++) {
        pctx.fillStyle = S.pixels[y * W + x] || '#1a2029';
        pctx.fillRect(x * CELL + 1, y * CELL + 1, CELL - 2, CELL - 2);
      }
    }
    if (hoverCell && !drawing) {
      const n = S.brush || 1, off = Math.floor((n - 1) / 2);
      const hx = Math.max(0, Math.min(W - n, hoverCell[0] - off));
      const hy = Math.max(0, Math.min(H - n, hoverCell[1] - off));
      pctx.strokeStyle = '#58a6ff';
      pctx.lineWidth = 2;
      pctx.strokeRect(hx * CELL + 1, hy * CELL + 1, n * CELL - 2, n * CELL - 2);
    }
  }
  let drawing = false, lastCell = null;
  function cellAt(ev) {
    const r = pixEdit.getBoundingClientRect();
    return [Math.floor((ev.clientX - r.left) / r.width * W), Math.floor((ev.clientY - r.top) / r.height * H)];
  }
  function stamp(cx, cy, erase, color, n) {
    const off = Math.floor((n - 1) / 2);
    for (let dy = 0; dy < n; dy++) {
      for (let dx = 0; dx < n; dx++) {
        const x = cx - off + dx, y = cy - off + dy;
        if (x < 0 || y < 0 || x >= W || y >= H) continue;
        S.pixels[y * W + x] = erase ? null : color;
      }
    }
  }
  function strokeTo(x, y, erase, color, n) {
    if (!lastCell) { stamp(x, y, erase, color, n); lastCell = [x, y]; return; }
    let x0 = lastCell[0], y0 = lastCell[1];
    const dx = Math.abs(x - x0), dy = Math.abs(y - y0);
    const sx = x0 < x ? 1 : -1, sy = y0 < y ? 1 : -1;
    let err = dx - dy;
    for (;;) {
      stamp(x0, y0, erase, color, n);
      if (x0 === x && y0 === y) break;
      const e2 = 2 * err;
      if (e2 > -dy) { err -= dy; x0 += sx; }
      if (e2 < dx) { err += dx; y0 += sy; }
    }
    lastCell = [x, y];
  }
  pixEdit.addEventListener('pointerdown', (ev) => {
    drawing = true;
    try { pixEdit.setPointerCapture(ev.pointerId); } catch (e) { /* ignore */ }
    const [x, y] = cellAt(ev);
    if (x < 0 || y < 0 || x >= W || y >= H) return;
    lastCell = null;
    strokeTo(x, y, $('pixEraser').checked, pixActiveColor, S.brush);
    drawEditor();
    setPreview('pixels');
  });
  pixEdit.addEventListener('pointermove', (ev) => {
    const [x, y] = cellAt(ev);
    if (drawing) {
      if (x < 0 || y < 0 || x >= W || y >= H) return;
      strokeTo(x, y, $('pixEraser').checked, pixActiveColor, S.brush);
      drawEditor();
      setPreview('pixels');
    } else {
      hoverCell = [x, y];
      drawEditor();
    }
  });
  ['pointerup', 'pointercancel'].forEach((n) => pixEdit.addEventListener(n, () => { drawing = false; lastCell = null; drawEditor(); }));
  pixEdit.addEventListener('pointerleave', () => { hoverCell = null; drawEditor(); });
  $('brushSeg').addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b) return;
    S.brush = +b.dataset.b;
    $('brushSeg').querySelectorAll('button').forEach((x) => x.classList.toggle('active', x === b));
    drawEditor();
  });
  pixEdit.addEventListener('contextmenu', (ev) => ev.preventDefault());

  function collectCanvasPixels() {
    const px = {};
    for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
      const c = S.pixels[y * W + x];
      if (c) px[x + ',' + y] = c;
    }
    return px;
  }
  function loadPixelsIntoCanvas(pxMap) {
    S.pixels.fill(null);
    Object.keys(pxMap || {}).forEach((k) => {
      const [xs, ys] = k.split(',');
      const x = +xs, y = +ys;
      if (x >= 0 && x < W && y >= 0 && y < H) S.pixels[y * W + x] = pxMap[k];
    });
    drawEditor();
    setPreview('pixels');
  }
  function renderPixGallery() {
    const box = $('pixGallery');
    if (!box) return;
    const cnt = $('pixGalleryCount');
    if (cnt) cnt.textContent = PIX_GAL.items.length + ' сохр.';
    if (!PIX_GAL.items.length) {
      box.innerHTML = '<div class="ex-empty" style="grid-column:1/-1">Коллекция пуста — нарисуйте арт и нажмите «Сохранить»</div>';
      return;
    }
    box.innerHTML = PIX_GAL.items.map((it) =>
      '<div class="pix-card' + (PIX_GAL.currentId === it.id ? ' active' : '') + '" data-pix-id="' + escAttr(it.id) + '">' +
        '<div class="pix-card-thumb"><img src="/api/pixels/gallery/' + encodeURIComponent(it.id) + '/preview?t=' + Math.round((it.updated_at || 0) * 1000) + '" alt="' + escAttr(it.name) + '"></div>' +
        '<div class="pix-card-foot">' +
          '<div class="pix-card-info"><div class="pix-card-name">' + escAttr(it.name) + '</div><div class="pix-card-sub">' + (it.count || Object.keys(it.pixels || {}).length) + ' px</div></div>' +
          '<button type="button" class="pix-card-btn play" data-pix-play="' + escAttr(it.id) + '" title="Отправить на панель">▶</button>' +
          '<button type="button" class="pix-card-btn del" data-pix-del="' + escAttr(it.id) + '" title="Удалить из коллекции">×</button>' +
        '</div>' +
      '</div>'
    ).join('');
  }
  async function pixGalleryLoad() {
    try {
      const r = await api('/api/pixels/gallery');
      PIX_GAL.items = (r && r.items) || [];
      PIX_GAL.loaded = true;
      renderPixGallery();
    } catch (e) { /* ignore */ }
  }
  if ($('pixGallery')) {
    $('pixGallery').addEventListener('click', async (e) => {
      const delBtn = e.target.closest('[data-pix-del]');
      if (delBtn) {
        e.stopPropagation();
        const id = delBtn.dataset.pixDel;
        try {
          const r = await api('/api/pixels/gallery/' + encodeURIComponent(id), { method: 'DELETE' });
          PIX_GAL.items = (r && r.items) || [];
          if (PIX_GAL.currentId === id) PIX_GAL.currentId = null;
          renderPixGallery();
          toast('Рисунок удалён из коллекции');
        } catch (err) { toast(err.message, true); }
        return;
      }
      const playBtn = e.target.closest('[data-pix-play]');
      if (playBtn) {
        e.stopPropagation();
        const it = PIX_GAL.items.find((x) => x.id === playBtn.dataset.pixPlay);
        if (!it) return;
        PIX_GAL.currentId = it.id;
        if ($('pixName')) $('pixName').value = it.name || '';
        loadPixelsIntoCanvas(it.pixels);
        renderPixGallery();
        try {
          await api('/api/pixels', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ pixels: it.pixels, save: true }) });
          activePanelMode = 'pixels';
          setNowPlaying('рисунок «' + it.name + '»');
          toast('На панели: «' + it.name + '»');
        } catch (err) { toast(err.message, true); }
        return;
      }
      const card = e.target.closest('[data-pix-id]');
      if (!card) return;
      const it = PIX_GAL.items.find((x) => x.id === card.dataset.pixId);
      if (!it) return;
      PIX_GAL.currentId = it.id;
      if ($('pixName')) $('pixName').value = it.name || '';
      loadPixelsIntoCanvas(it.pixels);
      renderPixGallery();
    });
  }

  $('pixClear').addEventListener('click', () => {
    S.pixels.fill(null);
    PIX_GAL.currentId = null;
    if ($('pixName')) $('pixName').value = '';
    drawEditor();
    setPreview('pixels');
    renderPixGallery();
  });
  if ($('pixSave')) {
    $('pixSave').addEventListener('click', async () => {
      const px = collectCanvasPixels();
      if (!Object.keys(px).length) { toast('Пустой рисунок — закрасьте хотя бы один пиксель', true); return; }
      const name = ($('pixName') && $('pixName').value || '').trim();
      try {
        const r = await api('/api/pixels/gallery', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: PIX_GAL.currentId, name, pixels: px }),
        });
        PIX_GAL.items = (r && r.items) || PIX_GAL.items;
        if (r && r.item) {
          PIX_GAL.currentId = r.item.id;
          if ($('pixName')) $('pixName').value = r.item.name;
          toast('Сохранено в коллекцию: «' + r.item.name + '»');
          addLog('pixel save ' + r.item.name);
        }
        renderPixGallery();
      } catch (err) { toast(err.message, true); }
    });
  }
  $('pixShow').addEventListener('click', async () => {
    const px = collectCanvasPixels();
    if (!Object.keys(px).length) { toast('Пустой рисунок', true); return; }
    try {
      await api('/api/pixels', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ pixels: px, save: true }),
      });
      activePanelMode = 'pixels';
      setNowPlaying('рисунок (' + Object.keys(px).length + ' px)');
      toast('Рисунок отправлен (' + Object.keys(px).length + ' px)');
      addLog('pixels ' + Object.keys(px).length + ' px');
    } catch (e) { toast(e.message, true); }
  });
  drawEditor();
  pixGalleryLoad();

  // ---------------------------------------------------------------- settings
  let SETTINGS = { tz: '', zones: [] };
  function tzLocalTime(tz) {
    try {
      return new Intl.DateTimeFormat('ru-RU', { timeZone: tz, hour: '2-digit', minute: '2-digit', second: '2-digit', day: '2-digit', month: '2-digit', year: 'numeric' }).format(new Date());
    } catch (e) { return '—'; }
  }
  function updateTzNow() {
    const tz = $('tzSel').value;
    if (!tz) return;
    $('tzNow').textContent = 'Время в выбранном поясе: ' + tzLocalTime(tz) + ' · ' + tz;
  }
  async function loadSettings() {
    let st;
    try { st = await api('/api/settings'); } catch (e) { $('tzNow').textContent = e.message; return; }
    SETTINGS = st;
    const sel = $('tzSel');
    sel.innerHTML = '';
    const pop = document.createElement('optgroup'); pop.setAttribute('label', 'Популярные');
    const oth = document.createElement('optgroup'); oth.setAttribute('label', 'Все часовые пояса');
    st.zones.forEach((z) => {
      const o = document.createElement('option');
      o.value = z.id;
      o.textContent = z.id.replace('_', ' ') + (z.offset ? ' (' + z.offset + ')' : '');
      (z.popular ? pop : oth).appendChild(o);
    });
    sel.appendChild(pop); sel.appendChild(oth);
    sel.value = st.tz;
    updateTzNow();
  }
  $('tzSel').addEventListener('change', updateTzNow);
  $('saveTz').addEventListener('click', async () => {
    const tz = $('tzSel').value;
    if (!tz) return;
    $('saveTz').disabled = true;
    try {
      const r = await api('/api/settings', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ tz }),
      });
      toast('Часовой пояс: ' + tz + (r.synced ? ' · часы панели синхронизированы' : ' · панель не подключена, применится при подключении'));
      addLog('timezone ' + tz);
      updateTzNow();
      refreshClockPreviews();
      fetchClockMain();
    } catch (e) { toast(e.message, true); }
    finally { $('saveTz').disabled = false; }
  });
  setInterval(() => {
    const active = document.querySelector('#tabs .tab.active');
    if (active && active.dataset.t === 'settings') updateTzNow();
  }, 1000);

  // ---------------------------------------------------------------- gateway
  let GW_STATE = null;
  let GW_DEVICES = [];
  let gwBusy = false;
  let gwBusyText = '';
  let gwScanning = false;
  let gwWaitUntil = 0;
  let gwIpDirty = false;
  let gwCatalogFw = '2.9.0';
  let gwCatalogBoards = [];
  let gwUpdateBoardPicked = false;

  function gwCompareFw(a, b) {
    const pa = String(a || '').replace(/^v/i, '').split('.').map((x) => parseInt(x, 10) || 0);
    const pb = String(b || '').replace(/^v/i, '').split('.').map((x) => parseInt(x, 10) || 0);
    for (let i = 0; i < 3; i++) {
      const da = pa[i] || 0, db = pb[i] || 0;
      if (da < db) return -1;
      if (da > db) return 1;
    }
    return 0;
  }

  function gwGuessBoardId(gw) {
    const disp = String((gw && gw.display) || '').toLowerCase();
    const chip = String((gw && gw.chip) || '').toUpperCase();
    if (disp === 'epaper') return 'lilygo-t3s3-epaper';
    if (disp === 'oled') return 'esp32-oled';
    if (chip.indexOf('C3') !== -1) return 'esp32c3-headless';
    if (chip.indexOf('S3') !== -1) {
      // Pre-2.7 gateways (< 2.7.0) did not report `display` and only ran on LilyGo T3S3 E-Paper.
      if (!disp && gw && gw.fw && gwCompareFw(gw.fw, '2.7.0') < 0) return 'lilygo-t3s3-epaper';
      return 'esp32s3-headless';
    }
    return 'esp32-headless';
  }

  function gwRender() {
    const g = GW_STATE || {};
    const gw = g.gateway || {};
    const online = !!gw.online;
    const active = g.transport === 'gateway';
    const pconn = !!(g.panel && g.panel.connected);
    const autoOn = !!(g.last && g.last.auto);
    const switching = !!(g.gateway_url && g.transport && !pconn && autoOn && !gwBusy);
    $('gwDot').className = 'gw-dot ' + (online ? 'ok' : 'off');
    $('gwStateText').textContent = online ? 'в сети' : (g.gateway_ip ? 'не в сети' : 'IP не указан');
    if (!gwBusy && !gwIpDirty && document.activeElement !== $('gwIpInput') && GW_STATE) {
      $('gwIpInput').value = g.gateway_ip || '';
    }
    $('gwAdopted').textContent = online ? (gw.adopted ? 'Да' : 'Нет') : '—';
    $('gwIp').textContent = online && gw.ip ? gw.ip : '—';
    $('gwRssi').textContent = (online && gw.rssi != null) ? (gw.rssi + ' дБм') : '—';
    if ($('gwBleRssi')) {
      const br = gw.panel && gw.panel.rssi;
      $('gwBleRssi').textContent = (online && pconn && br != null && br < 0) ? (br + ' дБм') : '—';
    }
    const hasUpdate = !!(online && gw.fw && gwCatalogFw && gwCompareFw(gw.fw, gwCatalogFw) < 0);
    $('gwFw').textContent = (online && gw.fw)
      ? ('v' + gw.fw + (hasUpdate ? (' · доступно v' + gwCatalogFw) : ''))
      : '—';
    $('gwMac').textContent = (online && gw.mac) ? gw.mac : '—';
    if ($('gwUpdateBox') && $('gwUpdateBoard') && $('gwUpdateOtaBtn')) {
      if (hasUpdate && gwCatalogBoards.length) {
        $('gwUpdateBox').style.display = '';
        if ($('gwUpdateTitle')) {
          $('gwUpdateTitle').textContent = 'Доступно обновление прошивки по Wi‑Fi · v' + gwCatalogFw;
        }
        const bsel = $('gwUpdateBoard');
        const isRu = window.kledGetLang && window.kledGetLang() === 'ru';
        const want = (gwUpdateBoardPicked && bsel.value) ? bsel.value : gwGuessBoardId(gw);
        bsel.innerHTML = gwCatalogBoards.map((b) =>
          '<option value="' + plEsc(b.id) + '"' + (b.id === want ? ' selected' : '') + '>' +
          plEsc((isRu && b.name_ru) ? b.name_ru : b.name) + '</option>'
        ).join('');
        bsel.disabled = gwBusy || gwScanning;
        $('gwUpdateOtaBtn').disabled = gwBusy || gwScanning;
        $('gwUpdateOtaBtn').textContent = 'Обновить по Wi‑Fi · v' + gwCatalogFw;
      } else {
        $('gwUpdateBox').style.display = 'none';
      }
    }
    if ($('gwAutoAlarm')) {
      const aa = gw.auto_alarm;
      if (!online || !aa) $('gwAutoAlarm').textContent = '—';
      else if (!aa.synced) $('gwAutoAlarm').textContent = 'синхронизация…';
      else if (aa.active_count > 0) {
        $('gwAutoAlarm').textContent = 'вкл (' + aa.active_count + ')';
      } else $('gwAutoAlarm').textContent = aa.enabled ? 'вкл' : 'выкл';
    }
    if ($('gwAutoSleep')) {
      const asl = gw.auto_sleep;
      if (!online || !asl) $('gwAutoSleep').textContent = '—';
      else if (!asl.synced) $('gwAutoSleep').textContent = 'синхронизация…';
      else if (!asl.enabled) $('gwAutoSleep').textContent = 'выкл';
      else if (asl.state === 'sleep') $('gwAutoSleep').textContent = 'экран выключен';
      else if (asl.state === 'sleep_dim') $('gwAutoSleep').textContent = 'затухание';
      else $('gwAutoSleep').textContent = 'вкл';
    }
    let bleText = '—';
    if (online) {
      if (pconn) {
        const pn = (g.panel && g.panel.name) ? (' · ' + g.panel.name) : '';
        bleText = 'подключена' + pn;
      } else if (switching) bleText = 'подключаю…';
      else if (gw.scanning) bleText = 'сканирую…';
      else bleText = 'нет соединения';
    }
    $('gwBle').textContent = bleText;
    $('gwSaveIp').disabled = gwBusy || gwScanning;
    $('gwScanBtn').disabled = gwBusy || gwScanning || !online;
    $('gwScanBtn').textContent = gwScanning ? 'Сканирую…' : 'Найти панель';
    if ($('gwOtaBtn')) $('gwOtaBtn').disabled = gwBusy || gwScanning || !online;
    $('gwSeg').querySelectorAll('button').forEach((b) => {
      const on = (b.dataset.transport === 'gateway') === active;
      b.classList.toggle('active', on);
      b.disabled = !!gwBusy || (b.dataset.transport === 'gateway' && !online && !active);
    });
    // discovered panels list
    const box = $('gwDevices');
    if (GW_DEVICES.length) {
      box.style.display = '';
      box.innerHTML = '';
      GW_DEVICES.forEach((d) => {
        const row = document.createElement('div');
        row.className = 'gw-device';
        const info = document.createElement('div');
        info.className = 'gw-device-info';
        const nm = document.createElement('div');
        nm.className = 'gw-device-name';
        nm.textContent = d.name;
        const sub = document.createElement('div');
        sub.className = 'gw-device-sub';
        sub.textContent = d.address + ' · ' + (d.rssi != null ? d.rssi + ' дБм' : '—') +
          (d.model ? ' · ' + d.model.pid + ' ' + d.model.width + '×' + d.model.height : '');
        info.appendChild(nm); info.appendChild(sub);
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'btn primary gw-device-btn';
        btn.textContent = 'Подключить';
        btn.disabled = gwBusy;
        btn.addEventListener('click', () => gwConnectDevice(d));
        row.appendChild(info); row.appendChild(btn);
        box.appendChild(row);
      });
    } else {
      box.style.display = 'none';
      box.innerHTML = '';
    }
    if (gwBusy) { $('gwHint').textContent = gwBusyText || 'Подождите…'; return; }
    if (!GW_STATE) { $('gwHint').textContent = 'Мост недоступен — статус шлюза получить не удалось.'; return; }
    if (!g.gateway_url) {
      $('gwHint').textContent = 'Введите IP адрес шлюза и нажмите «Сохранить» — kLed подключится к шлюзу по сети.';
      return;
    }
    if (!online) {
      $('gwHint').textContent = 'Шлюз ' + (g.gateway_ip || '') + ' не отвечает. Проверьте питание платы и подключение к сети Wi‑Fi 2.4 ГГц (при первом запуске шлюз поднимает точку доступа kLed-Gateway).';
      return;
    }
    if (switching) {
      $('gwHint').textContent = active
        ? 'Подключаю панель через ESP32-шлюз…'
        : 'Подключаю панель через локальный BLE…';
      return;
    }
    if (gwScanning) {
      $('gwHint').textContent = 'Сканирую BLE рядом со шлюзом…';
      return;
    }
    if (GW_DEVICES.length) {
      $('gwHint').textContent = 'Найдено панелей рядом со шлюзом: ' + GW_DEVICES.length + '. Выберите нужную и нажмите «Подключить».';
      return;
    }
    if (active && pconn) {
      $('gwHint').textContent = 'Панель управляется через ESP32-шлюз ' + (g.gateway_ip || '') + '. Чтобы сменить панель, нажмите «Найти панель».';
    } else if (active && !pconn) {
      $('gwHint').textContent = 'Шлюз в сети. Нажмите «Найти панель», выберите устройство PixelJoy и нажмите «Подключить».';
    } else {
      $('gwHint').textContent = 'Сейчас используется локальный BLE на этом компьютере. Переключитесь на «ESP32-шлюз» или выберите панель через шлюз.';
    }
  }

  async function loadGateway(silent) {
    if (gwBusy || gwScanning) return;
    try {
      const g = await api('/api/gateway');
      // Do not let a slow poll overwrite an optimistic transport switch.
      const prev = GW_STATE;
      GW_STATE = g;
      if (prev && GW_STATE && GW_STATE.transport !== prev.transport && prev._optimistic) { /* keep server truth */ }
    } catch (e) {
      GW_STATE = null;
      if (!silent) addLog('gateway ' + e.message);
    }
    gwRender();
  }

  $('gwIpInput').addEventListener('input', () => { gwIpDirty = true; });
  $('gwSaveIp').addEventListener('click', async () => {
    const ip = ($('gwIpInput').value || '').trim();
    if (!ip) { toast('Введите IP адрес шлюза', true); $('gwIpInput').focus(); return; }
    gwBusy = true; gwBusyText = 'Проверяю шлюз ' + ip + '…'; gwRender();
    try {
      const r = await api('/api/gateway/config', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ip }),
      });
      GW_STATE = r;
      gwIpDirty = false;
      $('gwIpInput').value = r.gateway_ip || ip;
      GW_DEVICES = [];
      if (r.gateway && r.gateway.online) toast('Шлюз ' + (r.gateway_ip || ip) + ' в сети');
      else toast('IP сохранён, но шлюз ' + (r.gateway_ip || ip) + ' не отвечает', true);
      addLog('gateway ip ' + (r.gateway_ip || ip));
    } catch (err) { toast(err.message, true); }
    finally { gwBusy = false; gwRender(); refreshStatus(); pollLive(); }
  });
  $('gwIpInput').addEventListener('keydown', (e) => { if (e.key === 'Enter') $('gwSaveIp').click(); });

  $('gwScanBtn').addEventListener('click', async () => {
    if (gwBusy || gwScanning) return;
    gwScanning = true; GW_DEVICES = []; gwRender();
    try {
      const r = await api('/api/gateway/scan', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ timeout_ms: 8000 }),
      });
      GW_DEVICES = r.devices || [];
      if (!GW_DEVICES.length) toast('Панели PixelJoy рядом со шлюзом не найдены', true);
      else addLog('gateway scan: ' + GW_DEVICES.map((d) => d.name).join(', '));
      await loadGateway(true);
    } catch (err) { toast(err.message, true); }
    finally { gwScanning = false; refreshStatus(); }
    gwRender();
  });

  async function gwConnectDevice(d) {
    if (gwBusy) return;
    gwBusy = true; gwBusyText = 'Подключаю ' + d.name + ' через шлюз…'; gwRender();
    try {
      const r = await api('/api/gateway/connect', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ address: d.address, name: d.name }),
      });
      GW_STATE = r;
      GW_DEVICES = [];
      toast('Панель подключена: ' + d.name);
      addLog('gateway connect ' + d.name);
    } catch (err) { toast(err.message, true); }
    finally { gwBusy = false; gwRender(); refreshStatus(); pollLive(); }
  }

  $('gwSeg').addEventListener('click', async (e) => {
    const b = e.target.closest('button[data-transport]');
    if (!b || gwBusy || !GW_STATE) return;
    const transport = b.dataset.transport;
    if (transport === GW_STATE.transport) return;
    const prev = GW_STATE;
    GW_STATE = Object.assign({}, GW_STATE, { transport, panel: { connected: false } });
    gwBusy = true; gwBusyText = 'Переключаю транспорт…'; gwRender();
    try {
      const r = await api('/api/gateway/transport', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ transport }),
      });
      GW_STATE = r;
      GW_DEVICES = [];
      toast(transport === 'gateway' ? 'Транспорт: ESP32-шлюз' : 'Транспорт: локальный BLE');
      addLog('transport ' + transport);
    } catch (err) {
      GW_STATE = prev;
      toast(err.message, true);
    }
    finally { gwBusy = false; gwRender(); refreshStatus(); pollLive(); }
    gwWaitUntil = Date.now() + 25000;
  });

  if ($('gwOtaBtn') && $('gwOtaFile')) {
    $('gwOtaBtn').addEventListener('click', () => {
      if (gwBusy || gwScanning) return;
      $('gwOtaFile').value = '';
      $('gwOtaFile').click();
    });
    $('gwOtaFile').addEventListener('change', async () => {
      const f = $('gwOtaFile').files && $('gwOtaFile').files[0];
      if (!f) return;
      gwBusy = true; gwBusyText = 'Загружаю прошивку ' + f.name + ' по Wi‑Fi…'; gwRender();
      try {
        const fd = new FormData();
        fd.append('file', f, f.name);
        await api('/api/gateway/ota', { method: 'POST', body: fd });
        toast('Прошивка отправлена — шлюз перезагружается (~8 с)');
        addLog('gateway ota ' + f.name);
        gwWaitUntil = Date.now() + 25000;
        setTimeout(() => { loadGateway(true); refreshStatus(); }, 7000);
      } catch (err) {
        toast(err.message, true);
      } finally {
        gwBusy = false; gwRender();
      }
    });
  }
  if ($('gwUpdateBoard')) {
    $('gwUpdateBoard').addEventListener('change', () => { gwUpdateBoardPicked = true; });
  }
  if ($('gwUpdateOtaBtn') && $('gwUpdateBoard')) {
    $('gwUpdateOtaBtn').addEventListener('click', async () => {
      if (gwBusy || gwScanning) return;
      const boardId = $('gwUpdateBoard').value;
      if (!boardId) return;
      gwBusy = true;
      gwBusyText = 'Загружаю прошивку v' + gwCatalogFw + ' (' + boardId + ') по Wi‑Fi…';
      gwRender();
      try {
        await api('/api/gateway/ota/builtin', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ board_id: boardId }),
        });
        toast('Прошивка отправлена — шлюз перезагружается (~8 с)');
        addLog('gateway ota builtin ' + boardId + ' v' + gwCatalogFw);
        gwWaitUntil = Date.now() + 25000;
        setTimeout(() => { loadGateway(true); refreshStatus(); }, 7500);
      } catch (err) {
        toast(err.message, true);
      } finally {
        gwBusy = false; gwRender();
      }
    });
  }

  setInterval(() => {
    const active = document.querySelector('#tabs .tab.active');
    if (active && active.dataset.t === 'settings' && !gwBusy && !gwScanning) {
      loadGateway(true);
      if (Date.now() < gwWaitUntil) refreshStatus();
    }
  }, 2000);

  // ---------------------------------------------------------------- weather
  let weatherCitiesLoaded = false;
  let weatherPreviewSeq = 0;
  const weatherState = { cities: [], results: [], cityMap: {}, active: false, forecast: null, error: null, city: null, screen_sec: 8, loadingSeq: 0 };

  function renderWeatherTiming() {
    const val = Math.round((+weatherState.screen_sec || 8) * 10) / 10;
    const inp = $('weatherScreenSec');
    if (inp && document.activeElement !== inp) inp.value = String(val);
    document.querySelectorAll('.timing-quick[data-timing="weather"] .al-day').forEach((b) => {
      b.classList.toggle('on', Math.abs((+b.dataset.sec || 0) - val) < 0.05);
    });
  }
  async function saveWeatherTiming(secRaw) {
    const sec = Math.max(2, Math.min(120, Math.round((+secRaw || 8) * 10) / 10));
    try {
      const r = await api('/api/weather/prefs', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ screen_sec: sec }) });
      weatherState.screen_sec = (r && r.screen_sec != null) ? +r.screen_sec : sec;
      renderWeatherTiming();
      if ($('weatherIcon')) $('weatherIcon').src = '/api/weather/preview?t=' + Date.now();
      const activeTab = document.querySelector('#tabs .tab.active');
      if (activeTab && activeTab.dataset.t === 'weather') loadWeatherMainPreview();
      toast('Интервал смены экранов сохранён');
      addLog('weather screen ' + weatherState.screen_sec + ' s');
    } catch (e) { toast(e.message, true); renderWeatherTiming(); }
  }

  function fmtWeatherTemp(v) {
    if (v === null || v === undefined || isNaN(+v)) return '—';
    const r = Math.round(+v);
    if (r > 0) return '+' + r + '°';
    if (r < 0) return '−' + Math.abs(r) + '°';
    return '0°';
  }
  function weatherCityLabel(c) {
    return c.name + (c.country ? ', ' + c.country : '');
  }
  function weatherPopulateSelect(selectedCity) {
    const sel = $('weatherCity');
    if (!sel) return;
    weatherState.cityMap = {};
    [...weatherState.results, ...weatherState.cities].forEach((c) => { weatherState.cityMap[c.id] = c; });
    sel.innerHTML = '';
    const addGroup = (label, items) => {
      if (!items || !items.length) return;
      const g = document.createElement('optgroup');
      g.setAttribute('label', label);
      items.forEach((c) => {
        const o = document.createElement('option');
        o.value = c.id;
        o.textContent = weatherCityLabel(c) + (c.admin1 && c.admin1 !== c.name ? ' · ' + c.admin1 : '');
        g.appendChild(o);
      });
      sel.appendChild(g);
    };
    addGroup('Найдено', weatherState.results);
    addGroup('Популярные', weatherState.cities.filter((c) => c.popular));
    ['Россия', 'СНГ', 'Мир'].forEach((grp) => addGroup(grp, weatherState.cities.filter((c) => c.group === grp && !c.popular)));
    const sid = selectedCity && selectedCity.id;
    if (selectedCity && !weatherState.cityMap[sid]) {
      addGroup('Выбранный город', [selectedCity]);
      weatherState.cityMap[sid] = selectedCity;
    }
    if (sid && weatherState.cityMap[sid]) sel.value = sid;
  }
  function renderWeather() {
    const cond = $('weatherCond');
    const fc = weatherState.forecast;
    if (!fc) {
      cond.textContent = weatherState.error ? 'Нет данных' : 'Загрузка…';
      $('weatherTemp').textContent = '—';
      $('weatherMeta').textContent = weatherState.error || '';
      $('weatherUpdated').textContent = '';
      const im0 = $('weatherIcon'); im0.removeAttribute('src');
      return;
    }
    const cur = fc.current || {};
    const day = fc.daily || {};
    cond.textContent = cur.condition || day.condition || 'Погода';
    $('weatherTemp').textContent = fmtWeatherTemp(cur.temp);
    const meta = $('weatherMeta');
    meta.innerHTML = '';
    const line1 = document.createElement('div');
    if (day.tmax != null || day.tmin != null) line1.textContent = 'Днём ' + fmtWeatherTemp(day.tmax) + ' · ночью ' + fmtWeatherTemp(day.tmin);
    const line2 = document.createElement('div');
    const bits = [];
    if (day.precip_prob != null) bits.push('Осадки: ' + day.precip_prob + '%');
    if (day.wind_ms != null) bits.push('ветер ' + day.wind_ms + ' м/с');
    line2.textContent = bits.join(' · ');
    if (line1.textContent) meta.appendChild(line1);
    if (line2.textContent) meta.appendChild(line2);
    const upd = new Date((fc.fetched_at || Date.now() / 1000) * 1000);
    $('weatherUpdated').textContent = 'Обновлено: ' + upd.toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' }) + (fc.stale ? ' · данные могли устареть' : '');
    $('weatherIcon').src = '/api/weather/preview?t=' + Date.now();
  }
  async function loadWeatherMainPreview() {
    const seq = ++weatherPreviewSeq;
    try {
      const r = await fetch('/api/weather/sprite?t=' + Date.now(), { cache: 'no-store' });
      if (!r.ok || seq !== weatherPreviewSeq) return;
      const n = parseInt(r.headers.get('X-Frames') || '1', 10) || 1;
      const iv = parseInt(r.headers.get('X-Interval') || '140', 10) || 140;
      const url = URL.createObjectURL(await r.blob());
      const img = new Image();
      img.onload = () => {
        URL.revokeObjectURL(url);
        if (seq !== weatherPreviewSeq) return;
        S.fxSprite = img;
        S.fxFrames = n;
        S.fxInterval = iv;
        S.fxOnce = false;
        S.fxEffect = 'погода';
        fxFrameIdx = 0;
        fxAccumMs = 0;
        fxLastTs = performance.now();
        const activeTab = document.querySelector('#tabs .tab.active');
        if (activeTab && activeTab.dataset.t === 'weather') S.preview = 'fx';
      };
      img.src = url;
    } catch (e) { /* ignore */ }
  }
  async function loadWeather(opts) {
    opts = opts || {};
    const seq = ++weatherState.loadingSeq;
    try {
      if (!weatherCitiesLoaded) {
        const cr = await api('/api/weather/cities');
        weatherState.cities = (cr && cr.cities) || [];
        weatherCitiesLoaded = true;
      }
      const info = await api('/api/weather');
      if (seq !== weatherState.loadingSeq) return;
      weatherState.active = !!info.active;
      weatherState.forecast = info.forecast || null;
      weatherState.error = info.error || null;
      weatherState.city = info.city || null;
      weatherState.screen_sec = info.screen_sec != null ? +info.screen_sec : 8;
      renderWeatherTiming();
      weatherPopulateSelect(info.city);
      renderWeather();
      if (opts.loadMain !== false) {
        const activeTab = document.querySelector('#tabs .tab.active');
        if (activeTab && activeTab.dataset.t === 'weather') loadWeatherMainPreview();
      }
      if (weatherState.active && weatherState.forecast) {
        const cur = weatherState.forecast.current || {};
        setNowPlaying('погода · ' + (info.city ? info.city.name : '') + ' · ' + (cur.condition || '') + ' ' + fmtWeatherTemp(cur.temp));
      }
    } catch (e) {
      if (seq !== weatherState.loadingSeq) return;
      weatherState.error = e.message;
      weatherState.forecast = null;
      renderWeather();
    }
  }
  async function selectWeatherCity(city) {
    if (!city) return;
    $('weatherCond').textContent = 'Загрузка…';
    try {
      await api('/api/weather/settings', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ city_id: city.id, name: city.name, country: city.country, admin1: city.admin1, lat: city.lat, lon: city.lon }),
      });
      addLog('weather city ' + city.name);
      await loadWeather();
    } catch (e) { toast(e.message, true); }
  }
  async function searchWeather() {
    const q = ($('weatherSearch').value || '').trim();
    if (q.length < 2) { $('weatherSearchNote').textContent = 'Введите хотя бы 2 символа'; return; }
    $('weatherSearchNote').textContent = 'Поиск…';
    try {
      const r = await api('/api/weather/search?q=' + encodeURIComponent(q));
      const res = (r && r.results) || [];
      if (!res.length) { $('weatherSearchNote').textContent = 'Ничего не найдено'; return; }
      weatherState.results = res;
      $('weatherSearchNote').textContent = 'Найдено: ' + res.length + ' — выберите город в списке';
      weatherPopulateSelect(res[0]);
      await selectWeatherCity(res[0]);
    } catch (e) { $('weatherSearchNote').textContent = e.message; }
  }
  $('weatherCity').addEventListener('change', async () => {
    const c = weatherState.cityMap[$('weatherCity').value];
    if (c) await selectWeatherCity(c);
  });
  $('weatherSearchBtn').addEventListener('click', searchWeather);
  $('weatherSearch').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); searchWeather(); }
  });
  $('weatherShow').addEventListener('click', async () => {
    $('weatherShow').disabled = true;
    try {
      const r = await api('/api/weather/show', { method: 'POST' });
      if (r.error) toast('Погода: ' + r.error, true);
      else toast('Погода на панели'); refreshModeStatus();
      if (r.forecast) {
        weatherState.forecast = r.forecast;
        weatherState.active = true;
        weatherState.error = null;
        renderWeather();
      }
      addLog('weather show');
      loadWeatherMainPreview();
      refreshModeStatus();
    } catch (e) { toast(e.message, true); }
    finally { $('weatherShow').disabled = false; }
  });
  $('weatherStop').addEventListener('click', async () => {
    try {
      await api('/api/weather/stop', { method: 'POST' });
      weatherState.active = false;
      toast('Погода остановлена');
      addLog('weather stop');
      pollLive();
      refreshModeStatus();
    } catch (e) { toast(e.message, true); }
  });
  if ($('weatherScreenSec')) {
    document.querySelectorAll('.timing-quick[data-timing="weather"] .al-day').forEach((b) => {
      b.addEventListener('click', () => {
        const sec = +b.dataset.sec || 8;
        if ($('weatherScreenSec')) $('weatherScreenSec').value = String(sec);
        saveWeatherTiming(sec);
      });
    });
    $('weatherScreenSec').addEventListener('change', () => saveWeatherTiming($('weatherScreenSec').value));
  }
  $('weatherRefresh').addEventListener('click', async () => {
    $('weatherRefresh').disabled = true;
    try {
      const r = await api('/api/weather/refresh', { method: 'POST' });
      if (r.forecast) {
        weatherState.forecast = r.forecast;
        weatherState.error = null;
        renderWeather();
        loadWeatherMainPreview();
      }
      toast('Прогноз обновлён');
      addLog('weather refresh');
    } catch (e) { toast(e.message, true); }
    finally { $('weatherRefresh').disabled = false; }
  });

  // ---------------------------------------------------------------- astronomy & backup
  const ASTRO_UI = { screen_sec: 8 };
  function renderAstroTiming() {
    const val = Math.round((+ASTRO_UI.screen_sec || 8) * 10) / 10;
    const inp = $('astroScreenSec');
    if (inp && document.activeElement !== inp) inp.value = String(val);
    document.querySelectorAll('.timing-quick[data-timing="astro"] .al-day').forEach((b) => {
      b.classList.toggle('on', Math.abs((+b.dataset.sec || 0) - val) < 0.05);
    });
  }
  async function saveAstroTiming(secRaw) {
    const sec = Math.max(2, Math.min(120, Math.round((+secRaw || 8) * 10) / 10));
    try {
      const r = await api('/api/astro/prefs', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ screen_sec: sec }) });
      ASTRO_UI.screen_sec = (r && r.screen_sec != null) ? +r.screen_sec : sec;
      renderAstroTiming();
      if ($('astroPreviewImg')) $('astroPreviewImg').src = '/api/astro/preview?lang=' + encodeURIComponent(uiLang()) + '&t=' + Date.now();
      const activeTab = document.querySelector('#tabs .tab.active');
      if (activeTab && activeTab.dataset.t === 'astro') loadAstroMainPreview();
      toast('Интервал смены экранов сохранён');
      addLog('astro screen ' + ASTRO_UI.screen_sec + ' s');
    } catch (e) { toast(e.message, true); renderAstroTiming(); }
  }
  async function loadAstroMainPreview() {
    try {
      const r = await fetch('/api/astro/sprite?lang=' + encodeURIComponent(uiLang()) + '&t=' + Date.now());
      if (!r.ok) return;
      const n = parseInt(r.headers.get('X-Frames') || '1', 10) || 1;
      const iv = parseInt(r.headers.get('X-Interval') || '140', 10) || 140;
      const url = URL.createObjectURL(await r.blob());
      const img = new Image();
      img.onload = () => {
        URL.revokeObjectURL(url);
        const active = document.querySelector('#tabs .tab.active');
        if (!active || active.dataset.t !== 'astro') return;
        S.fxSprite = img;
        S.fxFrames = n;
        S.fxInterval = iv;
        S.fxOnce = false;
        S.fxEffect = 'астрономия';
        fxFrameIdx = 0; fxAccumMs = 0; fxLastTs = performance.now();
        S.preview = 'fx';
      };
      img.src = url;
    } catch (e) { /* ignore */ }
  }
  async function loadAstro() {
    try {
      const r = await api('/api/astro');
      const s = (r && r.summary) || {};
      const m = s.moon || {};
      const city = s.city || {};
      ASTRO_UI.screen_sec = (r && r.screen_sec != null) ? +r.screen_sec : 8;
      renderAstroTiming();
      if ($('astroCity')) $('astroCity').textContent = (city.name || 'Москва') + (city.country ? (' · ' + city.country) : '');
      if ($('astroMoonTitle')) $('astroMoonTitle').textContent = (m.name || 'Луна') + ' · ' + (m.illum != null ? m.illum : '—') + ' %';
      if ($('astroMoonSub')) $('astroMoonSub').textContent = 'Возраст Луны: ' + (m.age_days != null ? m.age_days : '—') + ' дн. из 29.5';
      if ($('astroSunrise')) $('astroSunrise').textContent = s.sunrise && s.sunrise !== '—' ? ('↑ ' + s.sunrise) : '—';
      if ($('astroSunset')) $('astroSunset').textContent = s.sunset && s.sunset !== '—' ? ('↓ ' + s.sunset) : '—';
      if ($('astroDayLen')) $('astroDayLen').textContent = s.day_length || '—';
      if ($('astroDelta')) {
        $('astroDelta').textContent = s.delta || '—';
        $('astroDelta').className = 'astro-val ' + ((s.delta_s || 0) >= 0 ? 'pos' : 'neg');
      }
      if ($('astroMoonImg')) $('astroMoonImg').src = '/api/astro/moon.png?t=' + Date.now();
      if ($('astroPreviewImg')) $('astroPreviewImg').src = '/api/astro/preview?lang=' + encodeURIComponent(uiLang()) + '&t=' + Date.now();
      loadAstroMainPreview();
      refreshModeStatus();
    } catch (e) {
      if ($('astroMoonTitle')) $('astroMoonTitle').textContent = 'Ошибка расчёта: ' + e.message;
    }
  }
  if ($('astroShow')) {
    $('astroShow').addEventListener('click', async () => {
      try {
        await api('/api/astro/show', { method: 'POST' });
        toast('Астрономия на панели');
        addLog('astro show');
        pollLive();
        refreshModeStatus();
      } catch (e) { toast(e.message, true); }
    });
  }
  if ($('astroScreenSec')) {
    document.querySelectorAll('.timing-quick[data-timing="astro"] .al-day').forEach((b) => {
      b.addEventListener('click', () => {
        const sec = +b.dataset.sec || 8;
        if ($('astroScreenSec')) $('astroScreenSec').value = String(sec);
        saveAstroTiming(sec);
      });
    });
    $('astroScreenSec').addEventListener('change', () => saveAstroTiming($('astroScreenSec').value));
  }
  if ($('astroStop')) {
    $('astroStop').addEventListener('click', async () => {
      try {
        await api('/api/astro/stop', { method: 'POST' });
        toast('Астрономия остановлена');
        addLog('astro stop');
        pollLive();
        refreshModeStatus();
      } catch (e) { toast(e.message, true); }
    });
  }

  if ($('backupExportBtn')) {
    $('backupExportBtn').addEventListener('click', () => {
      const a = document.createElement('a');
      a.href = '/api/backup?t=' + Date.now();
      a.download = '';
      document.body.appendChild(a);
      a.click();
      a.remove();
      toast('Скачивание бэкапа началось');
      addLog('backup export');
    });
  }
  if ($('backupImportBtn') && $('backupImportFile')) {
    $('backupImportBtn').addEventListener('click', () => {
      $('backupImportFile').value = '';
      $('backupImportFile').click();
    });
    $('backupImportFile').addEventListener('change', async () => {
      const f = $('backupImportFile').files && $('backupImportFile').files[0];
      if (!f) return;
      if ($('backupStatus')) $('backupStatus').textContent = 'Восстанавливаю…';
      try {
        const fd = new FormData();
        fd.append('file', f, f.name);
        const r = await api('/api/backup', { method: 'POST', body: fd });
        const sm = (r && r.summary) || {};
        const msg = 'Бэкап восстановлен (рисунков: ' + (sm.pixels || 0) + ', событий: ' + (sm.events || 0) + ', будильников: ' + (sm.alarms || 0) + ')';
        if ($('backupStatus')) $('backupStatus').textContent = 'Восстановлено из ' + f.name;
        toast(msg);
        addLog('backup import ' + f.name);
        PRESET_UI.loaded = false;
        PL_UI.loaded = false;
        loadHardwareUi();
        loadSettings();
        loadClockPrefs();
        loadPresets();
        pixGalleryLoad();
        evLoad();
        remLoad();
        alLoad();
        plLoad();
        loadHaTab();
        pollLive();
        refreshModeStatus();
      } catch (err) {
        if ($('backupStatus')) $('backupStatus').textContent = 'Ошибка импорта';
        toast(err.message, true);
      }
    });
  }

  // ---------------------------------------------------------------- ecology (AQI / UV / Kp)
  async function loadEcoMainPreview() {
    try {
      const r = await fetch('/api/eco/sprite?lang=' + encodeURIComponent(uiLang()) + '&t=' + Date.now());
      if (!r.ok) return;
      const n = parseInt(r.headers.get('X-Frames') || '1', 10) || 1;
      const iv = parseInt(r.headers.get('X-Interval') || '140', 10) || 140;
      const url = URL.createObjectURL(await r.blob());
      const img = new Image();
      img.onload = () => {
        URL.revokeObjectURL(url);
        const active = document.querySelector('#tabs .tab.active');
        if (!active || active.dataset.t !== 'eco') return;
        S.fxSprite = img;
        S.fxFrames = n;
        S.fxInterval = iv;
        S.fxOnce = false;
        S.fxEffect = 'экология';
        fxFrameIdx = 0; fxAccumMs = 0; fxLastTs = performance.now();
        S.preview = 'fx';
      };
      img.src = url;
    } catch (e) { /* ignore */ }
  }
  async function loadEco(forceRefresh) {
    try {
      const r = await api('/api/eco' + (forceRefresh ? '?refresh=true' : ''));
      const s = (r && r.summary) || {};
      const city = s.city || {};
      if ($('ecoCity')) $('ecoCity').textContent = (city.name || 'Москва') + (city.country ? (' · ' + city.country) : '');
      if ($('ecoHeadline')) {
        $('ecoHeadline').textContent = 'Воздух: ' + (s.aqi_label || '—') + ' · Магнитосфера: ' + (s.kp_label || '—');
      }
      if ($('ecoSub')) {
        $('ecoSub').textContent = s.stale ? 'Кэшированные данные (ожидание сети)' : 'Open‑Meteo Air Quality · NOAA SWPC Kp (обновляется раз в 30 мин)';
      }
      if ($('ecoAqi')) {
        $('ecoAqi').textContent = (s.eaqi != null ? ('EAQI ' + s.eaqi) : '—') + (s.us_aqi != null ? (' (US ' + s.us_aqi + ')') : '');
        $('ecoAqi').className = 'astro-val ' + (s.eaqi != null && s.eaqi <= 50 ? 'pos' : (s.eaqi != null && s.eaqi > 75 ? 'neg' : 'sun-up'));
      }
      if ($('ecoPm')) {
        $('ecoPm').textContent = (s.pm2_5 != null ? (s.pm2_5 + ' / ') : '— / ') + (s.pm10 != null ? (s.pm10 + ' мкг/м³') : '—');
      }
      if ($('ecoUv')) {
        $('ecoUv').textContent = (s.uv != null ? s.uv.toFixed(1) : '—') + (s.uv_label ? (' · ' + s.uv_label) : '');
        $('ecoUv').className = 'astro-val ' + (s.uv != null && s.uv >= 6 ? 'neg' : (s.uv != null && s.uv >= 3 ? 'sun-up' : 'pos'));
      }
      if ($('ecoKp')) {
        $('ecoKp').textContent = (s.kp != null ? ('Kp ' + s.kp.toFixed(1)) : '—') + (s.kp_label ? (' · ' + s.kp_label) : '');
        $('ecoKp').className = 'astro-val ' + (s.kp != null && s.kp >= 5 ? 'neg' : (s.kp != null && s.kp >= 4 ? 'sun-up' : 'pos'));
      }
      if ($('ecoPreviewImg')) $('ecoPreviewImg').src = '/api/eco/preview?lang=' + encodeURIComponent(uiLang()) + '&t=' + Date.now();
      loadEcoMainPreview();
      refreshModeStatus();
    } catch (e) {
      if ($('ecoHeadline')) $('ecoHeadline').textContent = 'Ошибка загрузки: ' + e.message;
    }
  }
  if ($('ecoRefresh')) $('ecoRefresh').addEventListener('click', () => loadEco(true));
  if ($('ecoShow')) {
    $('ecoShow').addEventListener('click', async () => {
      try {
        await api('/api/eco/show', { method: 'POST' });
        toast('Экология на панели');
        addLog('eco show');
        pollLive();
        refreshModeStatus();
      } catch (e) { toast(e.message, true); }
    });
  }
  if ($('ecoStop')) {
    $('ecoStop').addEventListener('click', async () => {
      try {
        await api('/api/eco/stop', { method: 'POST' });
        toast('Экология остановлена');
        addLog('eco stop');
        pollLive();
        refreshModeStatus();
      } catch (e) { toast(e.message, true); }
    });
  }

  // ---------------------------------------------------------------- Home Assistant / MQTT / Notify / Sensors
  const SENS_UI = { cards: [], rotate_s: 6, icons: ['home', 'temp', 'drop', 'co2', 'bolt', 'out'] };
  const SENS_ICON_NAMES = { home: 'Дом', temp: 'Термометр', drop: 'Влажность', co2: 'CO₂ / Воздух', bolt: 'Энергия', out: 'Улица' };
  function sensColorHex(c, fb) {
    const s = String(c || fb || 'ffd666').replace('#', '').trim();
    return '#' + (/^[0-9a-fA-F]{6}$/.test(s) ? s : (fb || 'ffd666'));
  }
  function renderSensorsList() {
    const box = $('sensList');
    if (!box) return;
    if ($('sensRotate')) $('sensRotate').value = SENS_UI.rotate_s || 6;
    if (!SENS_UI.cards.length) {
      box.innerHTML = '<div class="ex-empty">Карточек пока нет — нажмите «+ Карточка»</div>';
      return;
    }
    box.innerHTML = SENS_UI.cards.map((c, i) =>
      '<div class="sens-card">' +
        '<div class="sens-top">' +
          '<input type="checkbox" data-sn-i="' + i + '" data-sn-f="enabled"' + (c.enabled ? ' checked' : '') + ' title="Показывать карточку">' +
          '<select data-sn-i="' + i + '" data-sn-f="icon" class="sm">' + SENS_UI.icons.map((ic) => '<option value="' + ic + '"' + (ic === (c.icon || 'home') ? ' selected' : '') + '>' + (SENS_ICON_NAMES[ic] || ic) + '</option>').join('') + '</select>' +
          '<input type="text" class="grow" placeholder="Название (например: Комната)" value="' + plEsc(c.name || '') + '" data-sn-i="' + i + '" data-sn-f="name">' +
          '<div class="sens-mini"><img data-sn-img="' + i + '" src="/api/sensors/preview?index=' + i + '&t=' + Date.now() + '" alt=""></div>' +
          '<button type="button" class="ex-del" data-sn-del="' + i + '" title="Удалить">×</button>' +
        '</div>' +
        '<div class="sens-lines">' +
          '<div class="sens-line-box">' +
            '<div class="sens-line-row">' +
              '<span class="lbl micro" style="margin:0;min-width:58px">Строка 1</span>' +
              '<input type="text" class="grow" placeholder="Текущее значение (+23.4°C)" value="' + plEsc(c.line1_value || '') + '" data-sn-i="' + i + '" data-sn-f="line1_value">' +
              '<input type="text" style="width:54px" placeholder="Суфф." title="Суффикс (°C, %)" value="' + plEsc(c.line1_suffix || '') + '" data-sn-i="' + i + '" data-sn-f="line1_suffix">' +
              '<input type="hidden" value="' + sensColorHex(c.line1_color, 'ffd666') + '" data-sn-i="' + i + '" data-sn-f="line1_color" data-kcp-color>' +
            '</div>' +
            '<div class="sens-line-row">' +
              '<input type="text" class="grow" placeholder="MQTT топик (опционально)" value="' + plEsc(c.line1_topic || '') + '" data-sn-i="' + i + '" data-sn-f="line1_topic">' +
              '<input type="text" style="width:92px" placeholder="JSON ключ" value="' + plEsc(c.line1_json_key || '') + '" data-sn-i="' + i + '" data-sn-f="line1_json_key">' +
            '</div>' +
          '</div>' +
          '<div class="sens-line-box">' +
            '<div class="sens-line-row">' +
              '<span class="lbl micro" style="margin:0;min-width:58px">Строка 2</span>' +
              '<input type="text" class="grow" placeholder="Текущее значение (CO2 610)" value="' + plEsc(c.line2_value || '') + '" data-sn-i="' + i + '" data-sn-f="line2_value">' +
              '<input type="text" style="width:54px" placeholder="Суфф." title="Суффикс (%, ppm)" value="' + plEsc(c.line2_suffix || '') + '" data-sn-i="' + i + '" data-sn-f="line2_suffix">' +
              '<input type="hidden" value="' + sensColorHex(c.line2_color, '37eb91') + '" data-sn-i="' + i + '" data-sn-f="line2_color" data-kcp-color>' +
            '</div>' +
            '<div class="sens-line-row">' +
              '<input type="text" class="grow" placeholder="MQTT топик (опционально)" value="' + plEsc(c.line2_topic || '') + '" data-sn-i="' + i + '" data-sn-f="line2_topic">' +
              '<input type="text" style="width:92px" placeholder="JSON ключ" value="' + plEsc(c.line2_json_key || '') + '" data-sn-i="' + i + '" data-sn-f="line2_json_key">' +
            '</div>' +
          '</div>' +
        '</div>' +
      '</div>'
    ).join('');
    enhanceColorPickers(box);
  }
  async function saveSensors(silent) {
    try {
      SENS_UI.rotate_s = Math.max(3, Math.min(60, parseInt(($('sensRotate') && $('sensRotate').value) || '6', 10) || 6));
      const r = await api('/api/sensors', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ rotate_s: SENS_UI.rotate_s, cards: SENS_UI.cards }),
      });
      if (r && r.state) {
        SENS_UI.cards = r.state.cards || [];
        SENS_UI.rotate_s = r.state.rotate_s || 6;
      }
      renderSensorsList();
      if (!silent) toast('Датчики сохранены');
      pollLive();
      refreshModeStatus();
    } catch (e) { toast(e.message, true); }
  }
  function renderMqttStatus(st) {
    if (!$('mqttStateText') || !$('mqttDot')) return;
    if (!st || !st.enabled) {
      $('mqttDot').className = 'gw-dot';
      $('mqttStateText').textContent = 'Выключено';
      if ($('mqttHint')) $('mqttHint').textContent = 'Укажите адрес MQTT‑брокера Home Assistant (например Mosquitto) и включите автообнаружение.';
      return;
    }
    if (st.connected) {
      $('mqttDot').className = 'gw-dot on';
      $('mqttStateText').textContent = 'Подключён · ' + (st.broker || '');
      if ($('mqttHint')) $('mqttHint').textContent = 'HA Auto‑Discovery активен (' + (st.discovery_prefix || 'homeassistant') + '/…). Получено сообщений: ' + (st.messages_rx || 0);
    } else {
      $('mqttDot').className = 'gw-dot warn';
      $('mqttStateText').textContent = 'Нет связи с брокером';
      if ($('mqttHint')) $('mqttHint').textContent = st.last_error ? ('Ошибка MQTT: ' + st.last_error) : 'Подключаюсь к брокеру…';
    }
  }
  async function loadHaTab() {
    if ($('haNotifyCurl')) {
      $('haNotifyCurl').textContent = "curl -X POST " + location.origin + "/api/notify -H 'Content-Type: application/json' -d '{\"text\":\"Печать завершена!\",\"icon\":\"print\",\"color\":\"00d4ff\",\"duration\":12}'";
    }
    try {
      const [mr, sr] = await Promise.all([api('/api/mqtt'), api('/api/sensors?lang=' + encodeURIComponent(uiLang()))]);
      const cfg = (mr && mr.config) || {};
      if ($('mqttEnabled')) $('mqttEnabled').checked = !!cfg.enabled;
      if ($('mqttHost')) $('mqttHost').value = cfg.host || '';
      if ($('mqttPort')) $('mqttPort').value = cfg.port || 1883;
      if ($('mqttTls')) $('mqttTls').checked = !!cfg.tls;
      if ($('mqttUser')) $('mqttUser').value = cfg.username || '';
      if ($('mqttPass')) $('mqttPass').value = cfg.password || '';
      if ($('mqttPrefix')) $('mqttPrefix').value = cfg.topic_prefix || 'kled';
      if ($('mqttDisc')) $('mqttDisc').value = cfg.discovery_prefix || 'homeassistant';
      if ($('mqttDevName')) $('mqttDevName').value = cfg.device_name || 'kLed Panel';
      if ($('mqttApiToken')) $('mqttApiToken').value = cfg.api_token || '';
      renderMqttStatus(mr && mr.status);

      if (sr && sr.state) {
        SENS_UI.cards = sr.state.cards || [];
        SENS_UI.rotate_s = sr.state.rotate_s || 6;
        if (sr.icons && sr.icons.length) SENS_UI.icons = sr.icons;
        renderSensorsList();
      }
      refreshModeStatus();
    } catch (e) { toast(e.message, true); }
  }
  if ($('sensList')) {
    $('sensList').addEventListener('change', (e) => {
      const el = e.target.closest('[data-sn-i]');
      if (!el) return;
      const i = +el.dataset.snI, f = el.dataset.snF;
      const c = SENS_UI.cards[i];
      if (!c) return;
      if (f === 'enabled') c.enabled = el.checked;
      else if (f === 'line1_color' || f === 'line2_color') c[f] = el.value.replace('#', '');
      else c[f] = el.value;
      saveSensors(true);
    });
    $('sensList').addEventListener('click', (e) => {
      const del = e.target.closest('[data-sn-del]');
      if (!del) return;
      SENS_UI.cards.splice(+del.dataset.snDel, 1);
      saveSensors(true);
    });
  }
  if ($('sensAdd')) {
    $('sensAdd').addEventListener('click', () => {
      if (SENS_UI.cards.length >= 4) { toast('Максимум 4 карточки датчиков', true); return; }
      SENS_UI.cards.push({
        id: 's' + Date.now(), enabled: true, name: (window.tr ? window.tr('Датчик ') : 'Датчик ') + (SENS_UI.cards.length + 1), icon: 'temp',
        line1_topic: '', line1_json_key: '', line1_suffix: '°C', line1_color: 'ffd666', line1_value: '+22.0°C',
        line2_topic: '', line2_json_key: '', line2_suffix: '%', line2_color: '37eb91', line2_value: '45%',
      });
      saveSensors(true);
    });
  }
  if ($('sensSave')) $('sensSave').addEventListener('click', () => saveSensors(false));
  if ($('sensShow')) {
    $('sensShow').addEventListener('click', async () => {
      await saveSensors(true);
      try {
        await api('/api/sensors/show', { method: 'POST' });
        toast('Датчики дома на панели');
        addLog('sensors show');
        pollLive();
        refreshModeStatus();
      } catch (e) { toast(e.message, true); }
    });
  }
  if ($('sensStop')) {
    $('sensStop').addEventListener('click', async () => {
      try {
        await api('/api/sensors/stop', { method: 'POST' });
        toast('Датчики остановлены');
        pollLive();
        refreshModeStatus();
      } catch (e) { toast(e.message, true); }
    });
  }
  if ($('haNotifySend')) {
    $('haNotifySend').addEventListener('click', async () => {
      try {
        const text = ($('haNotifyText').value || '').trim();
        if (!text) { toast('Введите текст уведомления', true); return; }
        await api('/api/notify', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            text,
            icon: $('haNotifyIcon').value || 'check',
            color: ($('haNotifyColor').value || '#30d158').replace('#', ''),
            duration: Math.max(3, Math.min(120, parseInt($('haNotifyDur').value || '8', 10) || 8)),
          }),
        });
        toast('Уведомление показано на панели');
        addLog('notify: ' + text);
        pollLive();
      } catch (e) { toast(e.message, true); }
    });
  }
  if ($('haNotifyDismiss')) {
    $('haNotifyDismiss').addEventListener('click', async () => {
      try { await api('/api/notify/dismiss', { method: 'POST' }); pollLive(); } catch (e) { toast(e.message, true); }
    });
  }
  if ($('mqttSave')) {
    $('mqttSave').addEventListener('click', async () => {
      try {
        const r = await api('/api/mqtt', {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            enabled: $('mqttEnabled').checked,
            host: $('mqttHost').value.trim(),
            port: parseInt($('mqttPort').value || '1883', 10) || 1883,
            tls: $('mqttTls').checked,
            username: $('mqttUser').value.trim(),
            password: $('mqttPass').value,
            topic_prefix: $('mqttPrefix').value.trim() || 'kled',
            discovery_prefix: $('mqttDisc').value.trim() || 'homeassistant',
            device_name: $('mqttDevName').value.trim() || 'kLed Panel',
            api_token: $('mqttApiToken').value,
          }),
        });
        renderMqttStatus(r && r.status);
        toast('Настройки MQTT сохранены');
        setTimeout(async () => {
          try { const m2 = await api('/api/mqtt'); renderMqttStatus(m2 && m2.status); } catch (e) { /* ignore */ }
        }, 1400);
      } catch (e) { toast(e.message, true); }
    });
  }

  // ---------------------------------------------------------------- 1-click Browser Web Serial ESP32 Flasher + Improv Wi-Fi
  const WF_UI = { boards: [], fwVersion: '2.9.0', port: null, reader: null, busy: false };
  function wfUpdateSupportNote() {
    const el = $('wfSupportNote');
    if (!el) return;
    if ('serial' in navigator) {
      el.innerHTML = 'Web Serial активен в этом браузере. После прошивки плата сразу предложит настроить Wi‑Fi 2.4 ГГц по тому же USB‑кабелю и автоматически передаст свой IP в kLed.';
    } else if (!window.isSecureContext) {
      el.innerHTML = 'Браузер скрыл Web Serial, так как страница открыта по незащищённому <code>http://</code> (не localhost). Откройте kLed через HTTPS / localhost, либо в Chrome добавьте <code>' + plEsc(location.origin) + '</code> в <code>chrome://flags/#unsafely-treat-insecure-origin-as-secure</code>, либо скачайте готовый <code>.bin</code> кнопкой «Скачать .bin».';
    } else {
      el.textContent = 'Этот браузер не поддерживает Web Serial API — откройте страницу в Google Chrome, Microsoft Edge, Brave или Opera на компьютере.';
    }
  }
  async function loadWebFlashCatalog() {
    wfUpdateSupportNote();
    const sel = $('wfBoardSelect');
    if (!sel) return;
    try {
      const cat = await api('/api/gateway/webflash/catalog');
      WF_UI.boards = (cat && cat.boards) || [];
      WF_UI.fwVersion = (cat && cat.fw_version) || '2.9.0';
      gwCatalogBoards = WF_UI.boards;
      gwCatalogFw = WF_UI.fwVersion;
      if ($('wfVerBadge') && cat && cat.fw_version) $('wfVerBadge').textContent = 'v' + cat.fw_version + ' · Improv Wi‑Fi';
      const cur = sel.value || 'esp32-headless';
      const isRu = window.kledGetLang && window.kledGetLang() === 'ru';
      sel.innerHTML = WF_UI.boards.map((b) =>
        '<option value="' + plEsc(b.id) + '"' + (b.id === cur ? ' selected' : '') + '>' +
        plEsc((isRu && b.name_ru) ? b.name_ru : b.name) + (b.available ? '' : (isRu ? ' (не собран)' : ' (not built)')) + '</option>'
      ).join('');
      const syncDl = () => {
        if ($('wfDownloadLink') && sel.value) {
          $('wfDownloadLink').href = '/api/gateway/webflash/' + encodeURIComponent(sel.value) + '/factory.bin';
        }
        if ($('wfDownloadOtaLink') && sel.value) {
          $('wfDownloadOtaLink').href = '/api/gateway/webflash/' + encodeURIComponent(sel.value) + '/ota.bin';
        }
      };
      sel.onchange = syncDl;
      syncDl();
      gwRender();
    } catch (e) { /* ignore */ }
  }
  function wfSetProgress(show, text, pct) {
    if ($('wfProgressWrap')) $('wfProgressWrap').style.display = show ? '' : 'none';
    if ($('wfStatusText') && text != null) $('wfStatusText').textContent = text;
    if (pct != null) {
      const p = Math.max(0, Math.min(100, Math.round(pct)));
      if ($('wfPct')) $('wfPct').textContent = p + ' %';
      if ($('wfBar')) $('wfBar').style.width = p + '%';
    }
  }
  function improvBuildPacket(cmd, payloadBytes) {
    const data = new Uint8Array(2 + payloadBytes.length);
    data[0] = cmd;
    data[1] = payloadBytes.length;
    data.set(payloadBytes, 2);
    const out = new Uint8Array(9 + data.length + 2);
    const magic = [0x49, 0x4d, 0x50, 0x52, 0x4f, 0x56, 0x01, 0x03, data.length];
    out.set(magic, 0);
    out.set(data, 9);
    let csum = 0;
    for (let i = 0; i < 9 + data.length; i++) csum = (csum + out[i]) & 0xff;
    out[9 + data.length] = csum;
    out[9 + data.length + 1] = 0x0a;
    return out;
  }
  async function improvClosePort() {
    try { if (WF_UI.reader) { await WF_UI.reader.cancel(); WF_UI.reader.releaseLock(); } } catch (e) { /* ignore */ }
    WF_UI.reader = null;
    try { if (WF_UI.port) await WF_UI.port.close(); } catch (e) { /* ignore */ }
    WF_UI.port = null;
  }
  async function improvTransact(port, pkt, waitCmd, timeoutMs) {
    const writer = port.writable.getWriter();
    await writer.write(pkt);
    writer.releaseLock();
    const reader = port.readable.getReader();
    WF_UI.reader = reader;
    const dec = new TextDecoder();
    const results = [];
    let lastError = 0;
    let buf = new Uint8Array(0);
    const deadline = Date.now() + (timeoutMs || 8000);
    try {
      while (Date.now() < deadline) {
        const rem = Math.max(100, deadline - Date.now());
        const step = await Promise.race([
          reader.read(),
          new Promise((res) => setTimeout(() => res({ timeout: true }), rem)),
        ]);
        if (step.timeout || step.done) break;
        if (step.value && step.value.length) {
          const merged = new Uint8Array(buf.length + step.value.length);
          merged.set(buf, 0);
          merged.set(step.value, buf.length);
          buf = merged;
        }
        // Parse all complete IMPROV packets in buf
        let idx = 0;
        while (idx + 10 <= buf.length) {
          if (buf[idx] !== 0x49 || buf[idx + 1] !== 0x4d || buf[idx + 2] !== 0x50 ||
              buf[idx + 3] !== 0x52 || buf[idx + 4] !== 0x4f || buf[idx + 5] !== 0x56 || buf[idx + 6] !== 0x01) {
            idx++;
            continue;
          }
          const ptype = buf[idx + 7];
          const dlen = buf[idx + 8];
          if (idx + 9 + dlen + 1 > buf.length) break;
          const pdata = buf.slice(idx + 9, idx + 9 + dlen);
          idx += 9 + dlen + 1;
          if (ptype === 0x02 && pdata.length >= 1) {
            lastError = pdata[0];
            if (lastError !== 0 && waitCmd === 0x01) {
              buf = buf.slice(idx);
              return { error: lastError, results };
            }
          } else if (ptype === 0x04 && pdata.length >= 2) {
            const rcmd = pdata[0];
            const slenTotal = pdata[1];
            const strs = [];
            let p = 2;
            while (p < 2 + slenTotal && p < pdata.length) {
              const l = pdata[p++];
              strs.push(dec.decode(pdata.slice(p, p + l)));
              p += l;
            }
            if (rcmd === waitCmd) {
              if (waitCmd === 0x05) {
                if (!strs.length) { return { error: 0, results }; }
                results.push(strs);
              } else {
                return { error: 0, results: [strs] };
              }
            }
          }
        }
        if (idx > 0) buf = buf.slice(idx);
      }
    } finally {
      try { reader.releaseLock(); } catch (e) { /* ignore */ }
      WF_UI.reader = null;
    }
    return { error: lastError, results };
  }
  async function improvOpenSession(existingPort) {
    if (!('serial' in navigator)) { toast('Web Serial недоступен в этом браузере', true); return; }
    await improvClosePort();
    const port = existingPort || await navigator.serial.requestPort();
    await port.open({ baudRate: 115200 });
    WF_UI.port = port;
    if ($('wfImprovBox')) $('wfImprovBox').style.display = '';
    await improvScanNetworks();
  }
  async function improvScanNetworks() {
    if (!WF_UI.port) return;
    if ($('wfRescanWifi')) $('wfRescanWifi').disabled = true;
    wfSetProgress(true, 'Сканирую сети Wi‑Fi 2.4 ГГц на ESP32…', 100);
    try {
      const r = await improvTransact(WF_UI.port, improvBuildPacket(0x05, new Uint8Array(0)), 0x05, 7500);
      const sel = $('wfSsidList');
      if (sel) {
        sel.innerHTML = '<option value="">Выберите найденную сеть 2.4 ГГц (' + r.results.length + ') или впишите ниже…</option>' +
          r.results.map((s) => '<option value="' + plEsc(s[0]) + '">' + plEsc(s[0]) + ' (' + plEsc(s[1] || '') + ' дБм)</option>').join('');
        sel.onchange = () => { if (sel.value && $('wfWifiSsid')) { $('wfWifiSsid').value = sel.value; $('wfWifiPass').focus(); } };
      }
      wfSetProgress(true, 'Выберите сеть Wi‑Fi 2.4 ГГц и введите пароль', 100);
    } catch (e) {
      wfSetProgress(true, 'Введите SSID и пароль Wi‑Fi 2.4 ГГц ниже', 100);
    } finally {
      if ($('wfRescanWifi')) $('wfRescanWifi').disabled = false;
    }
  }
  if ($('wfRescanWifi')) $('wfRescanWifi').addEventListener('click', () => improvScanNetworks());
  if ($('wfImprovBtn')) {
    $('wfImprovBtn').addEventListener('click', async () => {
      try { await improvOpenSession(null); } catch (e) { toast(e.message, true); }
    });
  }
  if ($('wfSendWifiBtn')) {
    $('wfSendWifiBtn').addEventListener('click', async () => {
      const ssid = ($('wfWifiSsid').value || '').trim();
      const pass = $('wfWifiPass').value || '';
      if (!ssid) { toast('Введите название сети Wi‑Fi (SSID)', true); return; }
      if (!WF_UI.port) { toast('Сначала подключите USB‑порт платы', true); return; }
      const enc = new TextEncoder();
      const sb = enc.encode(ssid), pb = enc.encode(pass);
      const pl = new Uint8Array(2 + sb.length + pb.length);
      pl[0] = sb.length; pl.set(sb, 1);
      pl[1 + sb.length] = pb.length; pl.set(pb, 2 + sb.length);
      $('wfSendWifiBtn').disabled = true;
      wfSetProgress(true, 'Подключаю ESP32 к сети «' + ssid + '»…', 100);
      try {
        const res = await improvTransact(WF_UI.port, improvBuildPacket(0x01, pl), 0x01, 15500);
        if (res.error === 0 && res.results.length && res.results[0][0]) {
          const url = res.results[0][0];
          const ip = url.replace(/^https?:\/\//, '').replace(/\/.*$/, '');
          wfSetProgress(true, 'Готово! Шлюз получил IP ' + ip + ' и привязан к kLed.', 100);
          toast('Шлюз подключён к Wi‑Fi: ' + ip);
          await improvClosePort();
          if ($('gwIpInput')) { $('gwIpInput').value = ip; gwIpDirty = false; }
          try {
            await api('/api/gateway/config', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ url: ip, switch_transport: true }) });
            loadGateway();
          } catch (e) { /* ignore */ }
        } else {
          wfSetProgress(true, 'Не удалось подключиться — проверьте пароль и что сеть работает на 2.4 ГГц.', 100);
          toast('ESP32 не смогла подключиться к Wi‑Fi (проверьте пароль и 2.4 ГГц)', true);
        }
      } catch (e) {
        toast(e.message, true);
      } finally {
        $('wfSendWifiBtn').disabled = false;
      }
    });
  }
  if ($('wfFlashBtn')) {
    $('wfFlashBtn').addEventListener('click', async () => {
      if (WF_UI.busy) return;
      if (!('serial' in navigator)) {
        wfUpdateSupportNote();
        toast('Web Serial недоступен — откройте в Chrome/Edge по HTTPS или localhost', true);
        return;
      }
      const boardId = ($('wfBoardSelect') && $('wfBoardSelect').value) || 'esp32-headless';
      WF_UI.busy = true;
      $('wfFlashBtn').disabled = true;
      await improvClosePort();
      let transport = null;
      let rawPort = null;
      try {
        wfSetProgress(true, 'Загружаю чистый образ прошивки (' + boardId + ')…', 2);
        const fwResp = await fetch('/api/gateway/webflash/' + encodeURIComponent(boardId) + '/factory.bin?t=' + Date.now());
        if (!fwResp.ok) throw new Error('Образ прошивки не найден (' + fwResp.status + ')');
        const fwBuf = new Uint8Array(await fwResp.arrayBuffer());

        wfSetProgress(true, 'Выберите USB‑порт ESP32 в окне браузера…', 5);
        const espMod = await import('/static/vendor/esptool-js.js');
        rawPort = await navigator.serial.requestPort();
        transport = new espMod.Transport(rawPort, false);
        const loader = new espMod.ESPLoader({
          transport,
          baudrate: 460800,
          romBaudrate: 115200,
          terminal: { clean() {}, writeLine() {}, write() {} },
        });

        wfSetProgress(true, 'Перевожу ESP32 в режим загрузчика…', 10);
        const chipName = await loader.main();
        wfSetProgress(true, 'Подключено (' + chipName + '). Стираю и записываю прошивку…', 14);
        const bstr = loader.ui8ToBstr(fwBuf);
        await loader.writeFlash({
          fileArray: [{ data: bstr, address: 0x0 }],
          flashSize: 'keep',
          flashMode: 'keep',
          flashFreq: 'keep',
          eraseAll: false,
          compress: true,
          reportProgress: (_idx, written, total) => {
            const pct = 14 + (written / Math.max(1, total)) * 84;
            wfSetProgress(true, 'Запись прошивки (' + chipName + ')…', pct);
          },
        });
        wfSetProgress(true, 'Перезагружаю плату в новую прошивку v' + WF_UI.fwVersion + '…', 99);
        try { await loader.hardReset(); } catch (e) { /* ignore */ }
        try { await transport.disconnect(); } catch (e) { /* ignore */ }
        transport = null;

        wfSetProgress(true, 'Прошивка завершена! Открываю настройку Wi‑Fi по USB…', 100);
        toast('Плата успешно прошита! Теперь укажите Wi‑Fi 2.4 ГГц.');
        addLog('webflash ok: ' + boardId);
        await new Promise((r) => setTimeout(r, 1500));
        await improvOpenSession(rawPort);
      } catch (e) {
        try { if (transport) await transport.disconnect(); } catch (_e) { /* ignore */ }
        wfSetProgress(true, 'Ошибка прошивки: ' + (e && e.message ? e.message : String(e)), 0);
        toast('Ошибка прошивки: ' + (e && e.message ? e.message : String(e)), true);
      } finally {
        WF_UI.busy = false;
        $('wfFlashBtn').disabled = false;
      }
    });
  }

  // ---------------------------------------------------------------- playlist
  const PL_UI = { steps: [], types: [], scenes: [], presets: [], pixels: [], loaded: false };
  const PL_AUTO_DURATION_HINT = {
    events: 'Событие проигрывается до конца',
    sensors: 'Карточка датчика проигрывается до конца',
    finance: 'Карточка финансов проигрывается до конца',
  };
  function plEsc(v) { return String(v == null ? '' : v).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])); }
  function plTypeOptions(sel) { return PL_UI.types.map((t) => '<option value="' + t.id + '"' + (t.id === sel ? ' selected' : '') + '>' + plEsc(t.name) + '</option>').join(''); }
  function plSubSelect(st, i) {
    if (st.type === 'text') {
      return '<input type="text" data-pl-i="' + i + '" data-pl-f="text" value="' + plEsc(st.text || '') + '" placeholder="Бегущая строка или текст…" maxlength="600" style="flex:1;min-width:140px;width:auto">';
    }
    if (st.type === 'scene') {
      return '<select data-pl-i="' + i + '" data-pl-f="id" style="flex:1;min-width:130px;width:auto">' + PL_UI.scenes.map((s) => '<option value="' + s.id + '"' + ((st.id || 'storm') === s.id ? ' selected' : '') + '>' + plEsc(s.name) + '</option>').join('') + '</select>';
    }
    if (st.type === 'preset') {
      return '<select data-pl-i="' + i + '" data-pl-f="id" style="flex:1;min-width:130px;width:auto">' + PL_UI.presets.map((s) => '<option value="' + s.id + '"' + ((st.id || 'busy') === s.id ? ' selected' : '') + '>' + plEsc(s.name) + '</option>').join('') + '</select>';
    }
    if (st.type === 'pixels') {
      if (!PL_UI.pixels.length) {
        return '<span class="hint" style="flex:1">Нет сохранённых рисунков — сохраните арт в разделе «Пиксели»</span>';
      }
      const defId = st.id || PL_UI.pixels[0].id;
      return '<select data-pl-i="' + i + '" data-pl-f="id" style="flex:1;min-width:130px;width:auto">' + PL_UI.pixels.map((p) => '<option value="' + plEsc(p.id) + '"' + (defId === p.id ? ' selected' : '') + '>' + plEsc(p.name) + '</option>').join('') + '</select>';
    }
    return '<span class="hint" style="flex:1">' + ({
      clock: 'Часы · стиль и цвет из раздела «Часы»',
      weather: 'Погода · текущий город',
      astro: 'Астрономия · фаза Луны 12×12, восход/закат и световой день',
      eco: 'Экология · AQI воздуха, УФ‑индекс и геомагнитный Kp‑фон',
      sensors: 'Датчики дома · карточки из раздела «Умный дом»',
      events: 'События · по очереди',
      finance: 'Финансы · по очереди',
    }[st.type] || '') + '</span>';
  }
  function plRender() {
    const box = $('playlistSteps');
    if (!PL_UI.steps.length) { box.innerHTML = '<div class="ex-empty">Плейлист пуст — добавьте шаг</div>'; return; }
    box.innerHTML = PL_UI.steps.map((st, i) =>
      '<div class="ex-row">' +
      '<span class="ex-drag"><button type="button" data-pl-up="' + i + '" title="Выше">▲</button><button type="button" data-pl-down="' + i + '" title="Ниже">▼</button></span>' +
      '<span class="ex-idx">' + (i + 1) + '</span>' +
      '<select data-pl-i="' + i + '" data-pl-f="type" class="sm">' + plTypeOptions(st.type) + '</select>' +
      plSubSelect(st, i) +
      (PL_AUTO_DURATION_HINT[st.type]
        ? '<span class="hint ex-auto-duration">' + PL_AUTO_DURATION_HINT[st.type] + '</span>'
        : '<label class="ex-toggle">Длительность <input type="number" min="0" max="3600" value="' + (+st.duration || 0) + '" data-pl-i="' + i + '" data-pl-f="duration" class="xs"> с</label>') +
      '<button type="button" class="ex-del" data-pl-del="' + i + '" title="Удалить">×</button>' +
      '</div>'
    ).join('');
  }
  async function plSave() {
    try {
      const r = await api('/api/playlist', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ steps: PL_UI.steps }) });
      if (r && r.state) { PL_UI.steps = r.state.steps || PL_UI.steps; }
    } catch (e) { toast(e.message, true); }
  }
  async function plLoad() {
    try {
      const r = await api('/api/playlist');
      PL_UI.types = r.types || []; PL_UI.scenes = r.scenes || []; PL_UI.presets = r.presets || []; PL_UI.pixels = r.pixels || [];
      PL_UI.steps = ((r.state && r.state.steps) || []).map((s) => {
        const c = Object.assign({}, s);
        if (PL_AUTO_DURATION_HINT[c.type]) delete c.duration;
        else if (c.duration == null) c.duration = 10;
        return c;
      });
      PL_UI.loaded = true;
      plRender();
    } catch (e) { $('playlistSteps').innerHTML = '<div class="ex-empty">' + plEsc(e.message) + '</div>'; }
  }
  $('playlistSteps').addEventListener('change', async (e) => {
    const el = e.target.closest('[data-pl-i]');
    if (!el) return;
    const i = +el.dataset.plI, f = el.dataset.plF;
    if (!PL_UI.steps[i]) return;
    if (f === 'duration') {
      if (!PL_AUTO_DURATION_HINT[PL_UI.steps[i].type]) PL_UI.steps[i][f] = Math.max(0, Math.min(3600, +el.value || 0));
    } else if (f === 'type') {
      PL_UI.steps[i].type = el.value;
      if (PL_AUTO_DURATION_HINT[el.value]) delete PL_UI.steps[i].duration;
      else if (PL_UI.steps[i].duration == null) PL_UI.steps[i].duration = 10;
      if (el.value === 'pixels' && PL_UI.pixels[0]) PL_UI.steps[i].id = PL_UI.pixels[0].id;
      else delete PL_UI.steps[i].id;
    }
    else PL_UI.steps[i][f] = el.value;
    plRender();
    await plSave();
  });
  $('playlistSteps').addEventListener('click', async (e) => {
    const up = e.target.closest('[data-pl-up]'), dn = e.target.closest('[data-pl-down]'), del = e.target.closest('[data-pl-del]');
    if (up || dn) {
      const i = +(up ? up.dataset.plUp : dn.dataset.plDown), j = up ? i - 1 : i + 1;
      if (j < 0 || j >= PL_UI.steps.length) return;
      [PL_UI.steps[i], PL_UI.steps[j]] = [PL_UI.steps[j], PL_UI.steps[i]];
      plRender(); await plSave();
    } else if (del) {
      PL_UI.steps.splice(+del.dataset.plDel, 1); plRender(); await plSave();
    }
  });
  $('plAdd').addEventListener('click', async () => {
    PL_UI.steps.push({ type: 'clock', duration: 10 }); plRender(); await plSave();
  });
  $('plStart').addEventListener('click', async () => {
    try {
      await plSave();
      await api('/api/playlist/start', { method: 'POST' });
      toast('Плейлист запущен'); addLog('playlist start'); pollLive(); refreshModeStatus();
    } catch (e) { toast(e.message, true); }
  });
  $('plStop').addEventListener('click', async () => {
    try { await api('/api/playlist/stop', { method: 'POST' }); toast('Плейлист остановлен'); addLog('playlist stop'); pollLive(); refreshModeStatus(); }
    catch (e) { toast(e.message, true); }
  });

  // ---------------------------------------------------------------- events
  const EV_UI = { font: 'pixel', color: '#ffb020', duration: 8, countdown_lead_min: 10, celebrate_s: 3600, items: [], fonts: [], icons: [], active: false, fetchedAt: 0 };
  let evAutoReloadInFlight = false;
  let evLastAutoReloadAt = 0;
  function evColorHex(c) { const v = String(c || 'ffb020').replace('#', ''); return '#' + (/^[0-9a-fA-F]{6}$/.test(v) ? v : 'ffb020'); }
  function evLeadMin(v) {
    if (v === '' || v == null) return 10;
    const n = Math.round(Number(v));
    return Number.isFinite(n) ? Math.max(0, Math.min(120, n)) : 10;
  }
  function evDaysText(n) {
    const num = Math.trunc(Number(n) || 0);
    const a = Math.abs(num);
    if (uiLang() === 'ru') {
      let word = 'дней';
      if (!(a % 100 >= 11 && a % 100 <= 14)) {
        if (a % 10 === 1) word = 'день';
        else if (a % 10 >= 2 && a % 10 <= 4) word = 'дня';
      }
      return num + ' ' + word;
    }
    return num + (a === 1 ? ' day' : ' days');
  }
  function evBadgeInfo(ev, elapsedSec) {
    const celS = EV_UI.celebrate_s || 3600;
    if (ev.seconds_left != null) {
      const raw = ev.seconds_left - elapsedSec;
      const rem = raw > 0 ? Math.ceil(raw) : Math.floor(raw);
      if (rem >= 86400) return { text: evDaysText(Math.floor(rem / 86400)), cls: '' };
      if (rem > 0) {
        const hh = String(Math.floor(rem / 3600)).padStart(2, '0');
        const mm = String(Math.floor((rem % 3600) / 60)).padStart(2, '0');
        const ss = String(rem % 60).padStart(2, '0');
        return { text: hh + ':' + mm + ':' + ss, cls: ' live' };
      }
      if (rem >= -celS) return { text: 'салют!', cls: ' cel' };
      return { text: 'прошло', cls: '' };
    }
    if (ev.days == null) return { text: '', cls: '' };
    if (ev.days < 0) return { text: 'прошло', cls: '' };
    if (ev.today) return { text: 'салют!', cls: ' cel' };
    return { text: evDaysText(ev.days), cls: '' };
  }
  function evRender() {
    fillFontSelect($('evFont'), EV_UI.fonts.length ? EV_UI.fonts : UNIFIED_FONTS, EV_UI.font);
    $('evColor').value = evColorHex(EV_UI.color);
    $('evDuration').value = EV_UI.duration || 8;
    $('evCountLead').value = evLeadMin(EV_UI.countdown_lead_min);
    const box = $('evList');
    const elapsed = EV_UI.fetchedAt ? Math.max(0, (Date.now() - EV_UI.fetchedAt) / 1000) : 0;
    if (!EV_UI.items.length) {
      box.innerHTML = '<div class="ex-empty">Событий пока нет — добавьте, например «Новый год» или «Отпуск»</div>';
    } else {
      box.innerHTML = EV_UI.items.map((ev, i) => {
        const isOn = ev.enabled !== false;
        const b = evBadgeInfo(ev, elapsed);
        return '<div class="ex-row' + (isOn ? '' : ' off') + '">' +
          '<label class="ex-toggle ev-enable" title="' + (isOn ? 'Отключить событие' : 'Включить событие') + '"><input type="checkbox" data-ev-i="' + i + '" data-ev-f="enabled"' + (isOn ? ' checked' : '') + '>Вкл</label>' +
          '<span class="ex-idx">' + (i + 1) + '</span>' +
          '<input type="text" class="grow" placeholder="Название события" value="' + plEsc(localizeDefaultName(ev.name, 'Новое событие', 'New event')) + '" data-ev-i="' + i + '" data-ev-f="name">' +
          '<select data-ev-i="' + i + '" data-ev-f="icon" class="sm" title="Иконка">' + EV_UI.icons.map((ic) => '<option value="' + ic + '"' + (ic === (ev.icon || 'gift') ? ' selected' : '') + '>' + ({ gift: 'Подарок', tree: 'Ёлка', cake: 'Торт', case: 'Чемодан', heart: 'Сердце', star: 'Звезда', balloon: 'Шар' }[ic] || ic) + '</option>').join('') + '</select>' +
          '<input type="date" value="' + plEsc(ev.date || '') + '" data-ev-i="' + i + '" data-ev-f="date" title="Дата события">' +
          '<input type="time" value="' + plEsc(ev.time || '00:00') + '" data-ev-i="' + i + '" data-ev-f="time" title="Время события">' +
          '<span class="ev-days' + b.cls + '" data-ev-badge="' + i + '">' + b.text + '</span>' +
          '<label class="ev-yearly' + (ev.yearly ? ' on' : '') + '" title="Повторять ежегодно — после 1 ч салюта дата сама перенесётся на следующий год"><input type="checkbox" data-ev-i="' + i + '" data-ev-f="yearly"' + (ev.yearly ? ' checked' : '') + '>Ежегодно</label>' +
          '<input type="hidden" value="' + evColorHex(ev.color || EV_UI.color) + '" data-ev-i="' + i + '" data-ev-f="color" data-kcp-color>' +
          '<button type="button" class="ex-del" data-ev-del="' + i + '" title="Удалить">×</button>' +
          '</div>';
      }).join('');
    }
    enhanceColorPickers(box);
    const im = $('evPreviewImg');
    const hasEnabled = EV_UI.items.some((ev) => ev.enabled !== false);
    if (im) {
      if (hasEnabled) {
        im.style.display = '';
        im.src = '/api/events/preview?index=0&lang=' + encodeURIComponent(uiLang()) + '&t=' + Date.now();
      } else {
        im.removeAttribute('src');
        im.style.display = 'none';
      }
    }
  }
  setInterval(() => {
    if (!EV_UI.items.length || !EV_UI.fetchedAt) return;
    const active = document.querySelector('#tabs .tab.active');
    if (!active || active.dataset.t !== 'events') return;
    const elapsed = Math.max(0, (Date.now() - EV_UI.fetchedAt) / 1000);
    const celS = EV_UI.celebrate_s || 3600;
    const firstEnabledIdx = EV_UI.items.findIndex((x) => x.enabled !== false);
    let needRolloverReload = false;
    EV_UI.items.forEach((ev, i) => {
      if (ev.seconds_left != null && ev.seconds_left >= -celS && (ev.seconds_left - elapsed) < -(celS + 0.5)) {
        needRolloverReload = true;
      }
      const el = document.querySelector('[data-ev-badge="' + i + '"]');
      if (!el) return;
      const prev = el.textContent;
      const b = evBadgeInfo(ev, elapsed);
      const cls = 'ev-days' + b.cls;
      const disp = window.tr ? window.tr(b.text) : b.text;
      if (prev !== disp) el.textContent = b.text;
      if (el.className !== cls) el.className = cls;
      const celTxt = window.tr ? window.tr('салют!') : 'салют!';
      if (i === firstEnabledIdx && prev !== celTxt && b.text === 'салют!') {
        const im = $('evPreviewImg');
        if (im) {
          im.style.display = '';
          im.src = '/api/events/preview?index=0&lang=' + encodeURIComponent(uiLang()) + '&t=' + Date.now();
        }
      }
    });
    if (needRolloverReload && !evAutoReloadInFlight && (Date.now() - evLastAutoReloadAt > 3000)) {
      evAutoReloadInFlight = true;
      evLastAutoReloadAt = Date.now();
      evLoad().finally(() => { evAutoReloadInFlight = false; });
    }
  }, 200);
  let evSaveSeq = 0;
  async function evSave(silent) {
    const seq = ++evSaveSeq;
    try {
      const r = await api('/api/events', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ font: EV_UI.font, color: EV_UI.color.replace('#', ''), duration: Math.max(5, Math.min(60, +EV_UI.duration || 8)), countdown_lead_min: evLeadMin(EV_UI.countdown_lead_min), items: EV_UI.items.map((e) => ({ id: e.id, name: e.name, date: e.date, time: e.time || '00:00', icon: e.icon || 'gift', color: e.color || '', yearly: !!e.yearly, enabled: e.enabled !== false })) }) });
      if (seq !== evSaveSeq) return false; // a newer edit is already in flight
      if (r && r.celebrate_s) EV_UI.celebrate_s = +r.celebrate_s || 3600;
      if (r && typeof r.active === 'boolean') EV_UI.active = r.active;
      if (r && r.state) { EV_UI.font = r.state.font || EV_UI.font; EV_UI.color = evColorHex(r.state.color); EV_UI.duration = r.state.duration || EV_UI.duration; EV_UI.countdown_lead_min = evLeadMin(r.state.countdown_lead_min); EV_UI.items = r.state.items || []; EV_UI.fetchedAt = Date.now(); }
      evRender();
      if (!silent) toast('События сохранены');
      pollLive();
      refreshModeStatus();
      return true;
    } catch (e) { toast(e.message, true); return false; }
  }
  async function evLoad() {
    try {
      const r = await api('/api/events');
      const st = r.state || {};
      EV_UI.font = st.font || 'pixel'; EV_UI.color = evColorHex(st.color); EV_UI.duration = st.duration || 8;
      EV_UI.countdown_lead_min = evLeadMin(st.countdown_lead_min);
      if (r.celebrate_s) EV_UI.celebrate_s = +r.celebrate_s || 3600;
      EV_UI.items = st.items || []; EV_UI.fonts = r.fonts || []; EV_UI.icons = r.icons || []; EV_UI.active = !!r.active;
      EV_UI.fetchedAt = Date.now();
      evRender();
    } catch (e) { $('evList').innerHTML = '<div class="ex-empty">' + plEsc(e.message) + '</div>'; }
  }
  $('evList').addEventListener('change', async (e) => {
    const el = e.target.closest('[data-ev-i]');
    if (!el) return;
    const i = +el.dataset.evI, f = el.dataset.evF;
    if (!EV_UI.items[i]) return;
    if (f === 'name') EV_UI.items[i][f] = el.value.trim();
    else if (f === 'color') EV_UI.items[i][f] = el.value.replace('#', '');
    else if (f === 'yearly') EV_UI.items[i].yearly = el.checked;
    else if (f === 'enabled') EV_UI.items[i].enabled = el.checked;
    else EV_UI.items[i][f] = el.value;
    await evSave(true);
  });
  $('evList').addEventListener('click', async (e) => {
    const del = e.target.closest('[data-ev-del]');
    if (del) { EV_UI.items.splice(+del.dataset.evDel, 1); evRender(); await evSave(true); }
  });
  $('evFont').addEventListener('change', async () => { EV_UI.font = $('evFont').value; await evSave(true); });
  $('evColor').addEventListener('change', async () => { EV_UI.color = $('evColor').value; await evSave(true); });
  $('evDuration').addEventListener('change', async () => { EV_UI.duration = Math.max(5, Math.min(60, +$('evDuration').value || 8)); await evSave(true); });
  $('evCountLead').addEventListener('change', async () => { EV_UI.countdown_lead_min = evLeadMin($('evCountLead').value); $('evCountLead').value = EV_UI.countdown_lead_min; await evSave(true); });
  $('evAdd').addEventListener('click', async () => {
    const d = new Date(); d.setDate(d.getDate() + 7);
    EV_UI.items.push({ id: 'ev' + Date.now(), name: (window.tr ? window.tr('Новое событие') : 'Новое событие'), date: d.toISOString().slice(0, 10), time: '00:00', icon: 'gift', color: '', yearly: false, enabled: true, days: 7, today: false });
    evRender();
    await evSave(true);
  });
  $('evShow').addEventListener('click', async () => {
    if (!EV_UI.items.length) { toast('Добавьте хотя бы одно событие', true); return; }
    if (!EV_UI.items.some((it) => it.enabled !== false)) { toast('Включите хотя бы одно событие', true); return; }
    if (!(await evSave(true))) return;
    try { await api('/api/events/show', { method: 'POST' }); toast('События на панели'); addLog('events show'); pollLive(); refreshModeStatus(); }
    catch (e) { toast(e.message, true); }
  });
  $('evStop').addEventListener('click', async () => { try { await api('/api/events/stop', { method: 'POST' }); pollLive(); refreshModeStatus(); } catch (e) { toast(e.message, true); } });

  // ---------------------------------------------------------------- reminders
  const REM_UI = { font: 'pixel', fonts: [], items: [], active: null };
  function remColorHex(c) { const v = String(c || 'ffb020').replace('#', ''); return '#' + (/^[0-9a-fA-F]{6}$/.test(v) ? v : 'ffb020'); }
  function remRender() {
    fillFontSelect($('remFont'), REM_UI.fonts.length ? REM_UI.fonts : UNIFIED_FONTS, REM_UI.font);
    const im = $('remPreviewImg');
    if (im) im.src = REM_UI.items.length ? ('/api/reminders/preview?index=0&font=' + encodeURIComponent(REM_UI.font || 'pixel') + '&t=' + Date.now()) : '';
    const box = $('remList');
    if (!REM_UI.items.length) { box.innerHTML = '<div class="ex-empty">Напоминаний пока нет</div>'; return; }
    box.innerHTML = REM_UI.items.map((it, i) => {
      const rep = it.repeat || 'daily';
      let extra = '';
      if (rep === 'interval') {
        extra = '<label class="ex-toggle">каждые <input type="number" min="15" max="720" value="' + (+it.interval_min || 120) + '" data-rem-i="' + i + '" data-rem-f="interval_min" class="xs"> мин</label>' +
          '<input type="time" value="' + plEsc(it.window_start || '09:00') + '" data-rem-i="' + i + '" data-rem-f="window_start" title="С окна">' +
          '<input type="time" value="' + plEsc(it.window_end || '21:00') + '" data-rem-i="' + i + '" data-rem-f="window_end" title="До">';
      } else {
        extra = '<input type="time" value="' + plEsc(it.time || '12:00') + '" data-rem-i="' + i + '" data-rem-f="time">';
        if (rep === 'once') extra += '<input type="date" value="' + plEsc(it.date || '') + '" data-rem-i="' + i + '" data-rem-f="date" title="Дата">';
      }
      return '<div class="ex-row">' +
        '<label class="ex-toggle" title="Включить напоминание"><input type="checkbox" data-rem-i="' + i + '" data-rem-f="enabled"' + (it.enabled !== false ? ' checked' : '') + '>Вкл</label>' +
        extra +
        '<input type="text" class="grow" placeholder="Текст напоминания" value="' + plEsc(localizeDefaultName(it.text, 'Новое напоминание', 'New reminder')) + '" data-rem-i="' + i + '" data-rem-f="text">' +
        '<select data-rem-i="' + i + '" data-rem-f="repeat" class="sm">' +
          [['daily', 'Ежедневно'], ['weekdays', 'По будням'], ['once', 'Один раз'], ['interval', 'Каждые N мин']].map(([v, n]) => '<option value="' + v + '"' + (rep === v ? ' selected' : '') + '>' + n + '</option>').join('') +
        '</select>' +
        '<input type="hidden" value="' + remColorHex(it.color) + '" data-rem-i="' + i + '" data-rem-f="color" data-kcp-color>' +
        '<label class="ex-toggle"><input type="number" min="5" max="300" value="' + (+it.duration || 45) + '" data-rem-i="' + i + '" data-rem-f="duration" class="xs"> с</label>' +
        '<button type="button" class="ex-del" data-rem-del="' + i + '" title="Удалить">×</button>' +
        '</div>';
    }).join('');
    enhanceColorPickers(box);
  }
  async function remSave(silent) {
    try {
      const font = REM_UI.font || 'pixel';
      const r = await api('/api/reminders', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ font, items: REM_UI.items.map((it) => ({ ...it, font, color: String(it.color || 'ffb020').replace('#', '') })) }) });
      if (r && r.state) { REM_UI.font = r.state.font || REM_UI.font; REM_UI.items = r.state.items || REM_UI.items; }
      if (r && Array.isArray(r.fonts) && r.fonts.length) REM_UI.fonts = r.fonts;
      remRender();
      if (!silent) toast('Напоминания сохранены');
      return true;
    } catch (e) { toast(e.message, true); return false; }
  }
  async function remLoad() {
    try {
      const r = await api('/api/reminders');
      const st = r.state || {};
      REM_UI.font = st.font || 'pixel';
      REM_UI.fonts = r.fonts || [];
      REM_UI.items = st.items || []; REM_UI.active = r.active || null;
      remRender(); remRenderActive();
    } catch (e) { $('remList').innerHTML = '<div class="ex-empty">' + plEsc(e.message) + '</div>'; }
  }
  function remRenderActive() {
    const a = REM_UI.active;
    $('remDismiss').style.display = a ? '' : 'none';
    $('remActiveText').textContent = a ? ('Сейчас на панели: «' + String(a.text || '').slice(0, 30) + '»') : '';
  }
  async function reminderPoll() {
    try {
      const r = await api('/api/reminders');
      REM_UI.active = r.active || null;
      remRenderActive();
    } catch (e) { /* ignore */ }
  }
  $('remList').addEventListener('change', async (e) => {
    const el = e.target.closest('[data-rem-i]');
    if (!el) return;
    const i = +el.dataset.remI, f = el.dataset.remF;
    if (!REM_UI.items[i]) return;
    if (f === 'enabled') REM_UI.items[i].enabled = el.checked;
    else if (f === 'color') REM_UI.items[i].color = el.value.replace('#', '');
    else if (f === 'duration' || f === 'interval_min') REM_UI.items[i][f] = +el.value || (f === 'duration' ? 45 : 120);
    else REM_UI.items[i][f] = el.value.trim ? el.value.trim() : el.value;
    await remSave(true);
    if (f === 'repeat') remRender();
  });
  $('remList').addEventListener('click', async (e) => {
    const del = e.target.closest('[data-rem-del]');
    if (del) { REM_UI.items.splice(+del.dataset.remDel, 1); await remSave(true); }
  });
  if ($('remFont')) {
    $('remFont').addEventListener('change', async () => {
      REM_UI.font = $('remFont').value || 'pixel';
      REM_UI.items.forEach((it) => { it.font = REM_UI.font; });
      await remSave(true);
    });
  }
  $('remAdd').addEventListener('click', async () => {
    REM_UI.items.push({ id: 'rem' + Date.now(), text: (window.tr ? window.tr('Новое напоминание') : 'Новое напоминание'), time: '12:00', repeat: 'daily', color: 'ffb020', duration: 45, enabled: true, font: REM_UI.font || 'pixel', interval_min: 120, window_start: '09:00', window_end: '21:00' });
    await remSave(true);
  });
  $('remDismiss').addEventListener('click', async () => {
    try { await api('/api/reminders/dismiss', { method: 'POST' }); reminderPoll(); pollLive(); } catch (e) { toast(e.message, true); }
  });

  // ---------------------------------------------------------------- finance
  const FIN_UI = { items: [], rotate_s: 5, refresh_min: 10, stale: false, updated_at: 0 };
  function finFmt(v, item) {
    if (v == null || isNaN(+v)) return '—';
    const n = +v;
    if (item && item.type === 'crypto' && Math.abs(n) >= 10000) return Math.round(n / 1000) + 'K';
    if (item && item.type === 'crypto' && Math.abs(n) >= 1000) return n.toFixed(0);
    return n.toLocaleString('ru-RU', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }
  function finRender() {
    $('finRotate').value = FIN_UI.rotate_s || 5; $('finRefresh').value = FIN_UI.refresh_min || 10;
    const upd = FIN_UI.updated_at ? new Date(FIN_UI.updated_at * 1000).toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' }) : '—';
    $('finStatus').textContent = 'Обновлено: ' + upd + (FIN_UI.stale ? ' · данные могли устареть' : '') + ' · источник: ЦБ РФ / CoinGecko';
    $('finList').innerHTML = FIN_UI.items.map((it, i) => {
      const ch = it.change;
      const chHtml = ch == null ? '<span style="color:#8b8b95">—</span>' : '<span class="' + (ch >= 0 ? 'up' : 'down') + '">' + (ch >= 0 ? '▲' : '▼') + '</span>';
      return '<div class="ex-row">' +
        '<label class="ex-toggle"><input type="checkbox" data-fin-i="' + i + '"' + (it.enabled ? ' checked' : '') + '>' + plEsc(it.name || it.code) + '</label>' +
        '<span class="hint">' + (it.type === 'currency' ? 'ЦБ РФ' : 'CoinGecko') + '</span>' +
        '<span class="spacer" style="flex:1"></span>' +
        '<span class="ex-price">' + finFmt(it.price, it) + ' &nbsp; ' + chHtml + '</span>' +
        '</div>';
    }).join('') || '<div class="ex-empty">Нет инструментов</div>';
  }
  async function finLoad() {
    try {
      const r = await api('/api/finance');
      FIN_UI.items = r.items || []; FIN_UI.stale = !!r.stale; FIN_UI.updated_at = r.updated_at || 0;
      if (r.state) { FIN_UI.rotate_s = r.state.rotate_s || 5; FIN_UI.refresh_min = r.state.refresh_min || 10; }
      finRender();
    } catch (e) { $('finList').innerHTML = '<div class="ex-empty">' + plEsc(e.message) + '</div>'; }
  }
  async function finSave(silent) {
    try {
      const r = await api('/api/finance', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ items: FIN_UI.items.map((it) => ({ id: it.id, enabled: !!it.enabled })), rotate_s: +$('finRotate').value || 5, refresh_min: +$('finRefresh').value || 10 }) });
      if (r && r.state) { FIN_UI.rotate_s = r.state.rotate_s; FIN_UI.refresh_min = r.state.refresh_min; }
      if (!silent) { toast('Настройки финансов сохранены'); await finLoad(); }
      pollLive();
      return true;
    } catch (e) { toast(e.message, true); return false; }
  }
  $('finList').addEventListener('change', async (e) => {
    const el = e.target.closest('[data-fin-i]');
    if (!el) return;
    const i = +el.dataset.finI;
    if (!FIN_UI.items[i]) return;
    FIN_UI.items[i].enabled = el.checked;
    await finSave(true);
  });
  $('finSave').addEventListener('click', () => finSave(false));
  $('finShow').addEventListener('click', async () => {
    if (!FIN_UI.items.some((it) => it.enabled)) { toast('Включите хотя бы один инструмент', true); return; }
    try {
      await api('/api/finance', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ items: FIN_UI.items.map((it) => ({ id: it.id, enabled: !!it.enabled })), rotate_s: +$('finRotate').value || 5, refresh_min: +$('finRefresh').value || 10 }) });
      await api('/api/finance/show', { method: 'POST' });
      toast('Финансы на панели'); addLog('finance show'); pollLive(); refreshModeStatus();
    } catch (e) { toast(e.message, true); }
  });
  $('finStop').addEventListener('click', async () => { try { await api('/api/finance/stop', { method: 'POST' }); pollLive(); refreshModeStatus(); } catch (e) { toast(e.message, true); } });

  // ---------------------------------------------------------------- sleep mode
  const SL_UI = { state: null };
  const SL_DAYS = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс'];
  function slStatusText(st) {
    st = st || {};
    if (st.enabled === false) return 'Режим сна выключен — экран работает в обычном режиме.';
    const sl = st.sleep_at || '00:30';
    const wk = st.wake_at || '07:00';
    const mode = (st.runtime && st.runtime.mode) || 'awake';
    if (mode === 'off') return 'Сейчас режим сна: экран выключен до ' + wk + '.';
    if (mode === 'dim') return 'Плавное затухание перед сном · экран выключится в ' + sl + '.';
    return 'Сегодня экран погаснет в ' + sl + ' и включится в ' + wk + ' по расписанию сна.';
  }
  function slRenderStatus() {
    const st = SL_UI.state || {};
    const statusEl = $('sleepStatus');
    const rtMode = (st.runtime && st.runtime.mode) || 'awake';
    if (statusEl) {
      statusEl.textContent = slStatusText(st);
      statusEl.classList.toggle('is-sleep', st.enabled !== false && rtMode === 'off');
    }
    const badge = $('sleepStateBadge');
    if (badge) badge.textContent = st.enabled === false ? 'выключен' : (rtMode === 'off' ? 'экран выключен' : (rtMode === 'dim' ? 'затухание' : 'активен'));
  }
  function slRender() {
    const st = SL_UI.state || {};
    $('sleepEnabled').checked = st.enabled !== false;
    $('sleepAt').value = st.sleep_at || '00:30';
    $('wakeAt').value = st.wake_at || '07:00';
    const dimVal = String(st.dim_min || 0);
    $('sleepDim').value = Array.from($('sleepDim').options).some((o) => o.value === dimVal) ? dimVal : '0';
    $('sleepRestore').value = st.restore_last === false ? '0' : '1';
    const days = Array.isArray(st.days) ? st.days : [0, 1, 2, 3, 4, 5, 6];
    $('sleepDays').innerHTML = SL_DAYS.map((n, d) => '<button type="button" class="al-day' + (days.includes(d) ? ' on' : '') + '" data-sleep-day="' + d + '">' + n + '</button>').join('');
    slRenderStatus();
  }
  async function slSave(silent) {
    const st = SL_UI.state || {};
    const days = Array.isArray(st.days) ? st.days : [];
    const body = {
      enabled: $('sleepEnabled').checked,
      sleep_at: $('sleepAt').value || '00:30',
      wake_at: $('wakeAt').value || '07:00',
      days: days,
      dim_min: parseInt($('sleepDim').value, 10) || 0,
      restore_last: $('sleepRestore').value !== '0',
    };
    try {
      const r = await api('/api/sleep', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      if (r && r.state) SL_UI.state = r.state;
      slRenderStatus();
      if (!silent) { toast('Режим сна сохранён'); slRender(); }
      return true;
    } catch (e) { toast(e.message, true); return false; }
  }
  async function slLoad() {
    try {
      const r = await api('/api/sleep');
      SL_UI.state = (r && r.state) || {};
      slRender();
    } catch (e) { if ($('sleepStatus')) $('sleepStatus').textContent = e.message; }
  }
  async function slPoll() {
    const active = document.querySelector('#tabs .tab.active');
    if (!active || active.dataset.t !== 'sleep') return;
    try {
      const r = await api('/api/sleep');
      if (r && r.state) { SL_UI.state = Object.assign({}, SL_UI.state || { runtime: {} }, { runtime: r.state.runtime || {} }); slRenderStatus(); }
    } catch (e) { /* ignore */ }
  }
  if ($('sleepDays')) $('sleepDays').addEventListener('click', async (e) => {
    const btn = e.target.closest('[data-sleep-day]');
    if (!btn) return;
    const d = +btn.dataset.sleepDay;
    if (!SL_UI.state) SL_UI.state = {};
    const set = new Set(Array.isArray(SL_UI.state.days) ? SL_UI.state.days : []);
    if (set.has(d)) set.delete(d); else set.add(d);
    SL_UI.state.days = Array.from(set).sort();
    btn.classList.toggle('on', set.has(d));
    await slSave(true);
  });
  ['sleepEnabled', 'sleepAt', 'wakeAt', 'sleepDim', 'sleepRestore'].forEach((id) => {
    if (!$(id)) return;
    $(id).addEventListener('change', async () => {
      if (!SL_UI.state) SL_UI.state = {};
      SL_UI.state.enabled = $('sleepEnabled').checked;
      SL_UI.state.sleep_at = $('sleepAt').value || '00:30';
      SL_UI.state.wake_at = $('wakeAt').value || '07:00';
      SL_UI.state.dim_min = parseInt($('sleepDim').value, 10) || 0;
      SL_UI.state.restore_last = $('sleepRestore').value !== '0';
      await slSave(true);
    });
  });
  if ($('sleepSave')) $('sleepSave').addEventListener('click', () => slSave(false));

  // ---------------------------------------------------------------- alarm
  const AL_UI = { state: null, animations: [], active: null };
  const AL_DAYS = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс'];
  function alRender() {
    const st = AL_UI.state || {};
    $('alarmEnabled').checked = st.enabled !== false;
    const alarms = st.alarms || [];
    const box = $('alarmList');
    if (!alarms.length) box.innerHTML = '<div class="ex-empty">Будильников нет — нажмите «+ Добавить будильник»</div>';
    else {
      box.innerHTML = alarms.map((a, i) => {
        const isOn = a.enabled !== false;
        const days = Array.isArray(a.days) ? a.days : [];
        return '<div class="al-card' + (isOn ? '' : ' is-off') + '">' +
          '<div class="al-top">' +
            '<label class="sw al-enable"><input type="checkbox" data-al-i="' + i + '" data-al-f="enabled"' + (isOn ? ' checked' : '') + '>' +
              '<span>Будильник #' + (i + 1) + '</span>' +
              '<span class="al-state-pill">' + (isOn ? 'включён' : 'выключен') + '</span>' +
            '</label>' +
            '<button type="button" class="ex-del" data-al-del="' + i + '" title="Удалить будильник">×</button>' +
          '</div>' +
          '<div class="al-body">' +
            '<div class="al-field"><span class="lbl micro">Время</span>' +
              '<input type="time" value="' + plEsc(a.time || '07:00') + '" data-al-i="' + i + '" data-al-f="time">' +
            '</div>' +
            '<div class="al-field"><span class="lbl micro">Дни недели</span>' +
              '<div class="al-days">' +
                AL_DAYS.map((n, d) => '<button type="button" class="al-day' + (days.includes(d) ? ' on' : '') + '" data-al-day-i="' + i + '" data-day="' + d + '">' + n + '</button>').join('') +
              '</div>' +
            '</div>' +
            '<div class="al-field"><span class="lbl micro">Анимация рассвета</span>' +
              '<select data-al-i="' + i + '" data-al-f="animation">' +
                AL_UI.animations.map((an) => '<option value="' + an.id + '"' + ((a.animation || 'sun_digits') === an.id ? ' selected' : '') + '>' + plEsc(an.name) + '</option>').join('') +
              '</select>' +
            '</div>' +
            '<div class="al-field"><span class="lbl micro">Рассвет за</span>' +
              '<div class="al-unit"><input type="number" min="1" max="90" value="' + (+a.sunrise_min || 20) + '" data-al-i="' + i + '" data-al-f="sunrise_min"><span>мин</span></div>' +
            '</div>' +
            '<div class="al-field"><span class="lbl micro">Яркость</span>' +
              '<div class="al-unit"><input type="number" min="1" max="100" value="' + (+a.brightness || 70) + '" data-al-i="' + i + '" data-al-f="brightness"><span>%</span></div>' +
            '</div>' +
          '</div>' +
        '</div>';
      }).join('');
    }
    alUpdatePreview();
    alRenderActive();
  }
  function alRenderActive() {
    const rt = AL_UI.active || {};
    const on = !!rt.active_id;
    $('alarmDismiss').style.display = on ? '' : 'none';
    $('alarmActiveText').textContent = on ? (rt.phase === 'ring' ? 'Будильник звонит!' : 'Идёт рассвет…') : '';
  }
  function alStageTime(baseHm, sunriseMin, p) {
    const parts = String(baseHm || '07:00').split(':');
    const h = parseInt(parts[0], 10) || 7;
    const m = parseInt(parts[1], 10) || 0;
    const smin = Math.max(1, Math.min(90, parseInt(sunriseMin, 10) || 20));
    const offsetMin = Math.round((1.0 - Math.max(0, Math.min(1, p))) * smin);
    const total = ((h * 60 + m - offsetMin) % 1440 + 1440) % 1440;
    return String(Math.floor(total / 60)).padStart(2, '0') + ':' + String(total % 60).padStart(2, '0');
  }
  function alUpdatePreview() {
    const alarms = (AL_UI.state && AL_UI.state.alarms) || [];
    const a = alarms[0] || { animation: 'sun_digits', time: '07:00', sunrise_min: 20 };
    const anim = a.animation || 'sun_digits';
    const time = a.time || '07:00';
    const smin = a.sunrise_min || 20;
    const ps = [0.05, 0.35, 0.7, 1.0];
    const labels = ['старт', '35 %', '70 %', 'будильник'];
    $('alarmPreview').innerHTML = '<div class="ex-strip" style="grid-column:1/-1">' + ps.map((p, i) => '<div><img src="/api/alarms/preview?animation=' + encodeURIComponent(anim) + '&p=' + p + '&time=' + encodeURIComponent(alStageTime(time, smin, p)) + '&t=' + Date.now() + '" alt="Рассвет ' + labels[i] + '"><span>' + labels[i] + '</span></div>').join('') + '</div>';
  }
  async function alSave(silent) {
    const st = AL_UI.state || {};
    try {
      const r = await api('/api/alarms', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: $('alarmEnabled').checked, alarms: st.alarms || [] }) });
      if (r && r.state) AL_UI.state = r.state;
      if (!silent) { toast('Будильники сохранены'); alRender(); }
      return true;
    } catch (e) { toast(e.message, true); return false; }
  }
  async function alLoad() {
    try {
      const r = await api('/api/alarms');
      AL_UI.state = r.state || {}; AL_UI.animations = r.animations || []; AL_UI.active = r.active || {};
      alRender();
    } catch (e) { $('alarmList').innerHTML = '<div class="ex-empty">' + plEsc(e.message) + '</div>'; }
  }
  async function alarmPoll() {
    try { const r = await api('/api/alarms'); AL_UI.active = r.active || {}; alRenderActive(); } catch (e) { /* ignore */ }
  }
  $('alarmList').addEventListener('change', async (e) => {
    const el = e.target.closest('[data-al-i]');
    if (!el) return;
    const i = +el.dataset.alI, f = el.dataset.alF;
    const alarms = (AL_UI.state && AL_UI.state.alarms) || [];
    if (!alarms[i]) return;
    if (f === 'enabled') {
      alarms[i].enabled = el.checked;
      alRender();
    } else if (f === 'sunrise_min' || f === 'brightness') {
      alarms[i][f] = +el.value || (f === 'sunrise_min' ? 20 : 70);
    } else {
      alarms[i][f] = el.value;
    }
    await alSave(true);
    if (f === 'animation' || f === 'time' || f === 'sunrise_min') alUpdatePreview();
  });
  $('alarmList').addEventListener('click', async (e) => {
    const dayBtn = e.target.closest('[data-al-day-i]');
    if (dayBtn) {
      const i = +dayBtn.dataset.alDayI, d = +dayBtn.dataset.day;
      const alarms = (AL_UI.state && AL_UI.state.alarms) || [];
      if (!alarms[i]) return;
      const set = new Set(alarms[i].days || []);
      if (set.has(d)) set.delete(d); else set.add(d);
      alarms[i].days = Array.from(set).sort();
      dayBtn.classList.toggle('on', set.has(d));
      await alSave(true);
      return;
    }
    const del = e.target.closest('[data-al-del]');
    if (del) { AL_UI.state.alarms.splice(+del.dataset.alDel, 1); await alSave(true); alRender(); }
  });
  $('alarmAdd').addEventListener('click', async () => {
    if (!AL_UI.state) AL_UI.state = { alarms: [] };
    AL_UI.state.alarms.push({ id: 'a' + Date.now(), time: '07:00', days: [0, 1, 2, 3, 4], enabled: true, sunrise_min: 20, animation: 'sun_digits', brightness: 70 });
    await alSave(true); alRender();
  });
  ['alarmEnabled'].forEach((id) => { if ($(id)) $(id).addEventListener('change', () => alSave(true)); });
  $('alarmSave').addEventListener('click', () => alSave(false));
  $('alarmDismiss').addEventListener('click', async () => { try { await api('/api/alarms/dismiss', { method: 'POST' }); alarmPoll(); pollLive(); } catch (e) { toast(e.message, true); } });

  // ---------------------------------------------------------------- UI persistence (localStorage)
  const UI_KEY = 'kled_ui';
  function collectUI() {
    const active = document.querySelector('#tabs .tab.active');
    return {
      tab: active ? active.dataset.t : 'text',
      text: { text: $('txt').value, color: $('color').value,
              rainbow: $('rainbow').checked, font: 'pixel', size: 16,
              effect: $('fxSel').value, once: !!S.text.once },
      clock: { style: clockState.style, color: $('clockColor').value, h24: $('clockH24').checked },
      timer: { h: $('tHours').value, m: $('tMinutes').value, s: $('tSeconds').value,
               color: $('tColor').value },
    };
  }
  function saveUI() {
    try { localStorage.setItem(UI_KEY, JSON.stringify(collectUI())); } catch (e) { /* ignore */ }
  }
  function restoreUI() {
    let ui = null, migrated = false;
    try { ui = JSON.parse(localStorage.getItem(UI_KEY) || 'null'); } catch (e) { /* ignore */ }
    if (!ui) {
      try {
        const legacy = JSON.parse(localStorage.getItem('pj_ui_v2') || localStorage.getItem('pj_ui') || 'null');
        if (legacy) {
          ui = legacy;
          migrated = true;
        }
      } catch (e) { /* ignore */ }
    }
    if (!ui) return null;
    if (ui.text) {
      const t = ui.text;
      if (typeof t.text === 'string') {
        const tt = (t.text === 'PIXELJOY OK') ? 'KLED OK' : t.text;
        $('txt').value = tt; S.text.text = tt;
        if (tt !== t.text) migrated = true;
      }
      if (t.color) { $('color').value = t.color; S.text.color = t.color; }
      $('rainbow').checked = !!t.rainbow; S.text.rainbow = !!t.rainbow;
      if (t.font) {
        // Legacy font choices are normalised to the single fixed pixel face.
        const fs = $('fontSel');
        const exists = Array.from(fs.options).some((o) => o.value === t.font);
        S.text.font = exists ? t.font : 'pixel';
        fs.value = S.text.font;
      }
      S.text.size = 16;
      if ($('fontSize')) $('fontSize').value = 16;
      if ($('sizeVal')) $('sizeVal').textContent = '16 px';
      if (t.effect) { $('fxSel').value = t.effect; S.text.effect = t.effect; }
      S.text.once = !!t.once;
      syncLoopSeg();
    }
    if (ui.clock) {
      if (ui.clock.style) clockState.style = ui.clock.style;
      if (ui.clock.color) $('clockColor').value = ui.clock.color;
      $('clockH24').checked = ui.clock.h24 !== false;
    }
    if (ui.timer) {
      const t = ui.timer;
      if (t.h !== undefined) $('tHours').value = t.h;
      if (t.m !== undefined) $('tMinutes').value = t.m;
      if (t.s !== undefined) $('tSeconds').value = t.s;
      if (t.color) $('tColor').value = t.color;
      if (!$('tColor').value || $('tColor').value.toLowerCase() === '#00ff88') { $('tColor').value = '#ff453a'; migrated = true; }
    }
    if (migrated) {
      try {
        localStorage.removeItem('pj_ui_v2');
        localStorage.removeItem('pj_ui');
      } catch (e) { /* ignore */ }
      saveUI();
    }
    return ui;
  }
  document.addEventListener('input', saveUI);
  document.addEventListener('change', saveUI);

  // custom range fill + initial sync
  function updateRangeFill(el) {
    if (!el) return;
    const min = +el.min || 0, max = +el.max || 100, val = +el.value;
    el.style.setProperty('--pct', (Math.max(0, Math.min(1, (val - min) / Math.max(1, max - min))) * 100).toFixed(1) + '%');
  }
  document.querySelectorAll('input[type="range"]').forEach((r) => {
    updateRangeFill(r);
    r.addEventListener('input', () => updateRangeFill(r));
  });
  document.addEventListener('change', () => document.querySelectorAll('input[type="range"]').forEach(updateRangeFill));

  // If a new frontend build was deployed while this tab/PWA stayed open, reload once to pick it up.
  const ASSET_VERSION = (document.querySelector('meta[name="kled-asset-version"]') || {}).content || '';
  let updateCheckedAt = 0;
  async function checkForUpdate() {
    if (!ASSET_VERSION) return;
    if (Date.now() - updateCheckedAt < 15000) return;
    updateCheckedAt = Date.now();
    try {
      const v = await api('/api/version');
      if (v && v.asset_version && v.asset_version !== ASSET_VERSION) location.reload();
    } catch (e) { /* ignore */ }
  }
  document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') checkForUpdate(); });
  window.addEventListener('focus', checkForUpdate);
  setInterval(checkForUpdate, 30000);
  loadGateway(true);

  window.kledOnLangChange = function () {
    try { loadWebFlashCatalog(); } catch (e) { /* ignore */ }
    try { refreshClockPreviews(); fetchClockMain(); } catch (e) { /* ignore */ }
    try { PRESET_UI.loaded = false; loadPresets(); } catch (e) { /* ignore */ }
    try { LIVE.key = ''; pollLive(); refreshModeStatus(); } catch (e) { /* ignore */ }
    try { loadGateway(true); } catch (e) { /* ignore */ }
    const active = document.querySelector('#tabs .tab.active');
    const tab = active ? active.dataset.t : '';
    try {
      if (tab === 'astro') loadAstro();
      else if (tab === 'eco') loadEco(false);
      else if (tab === 'sleep') slLoad();
      else if (tab === 'alarm') alLoad();
      else if (tab === 'events') evLoad();
      else if (tab === 'ha') loadHaTab();
      else if (tab === 'presets') {
        const act = PRESET_UI.active;
        loadPresetMainPreview(act && act.active ? act.id : (PRESET_UI.mainId || 'busy'));
      }
      else if (tab === 'weather') loadWeather();
      else if (tab === 'settings') { loadSettings(); loadGateway(); }
    } catch (e) { /* ignore */ }
    try {
      const nt = $('haNotifyText');
      if (nt && (nt.value === 'DONE!' || nt.value === 'ГОТОВО!')) nt.value = (window.kledGetLang && window.kledGetLang() === 'ru') ? 'ГОТОВО!' : 'DONE!';
    } catch (e) { /* ignore */ }
  };
  // ---------------------------------------------------------------- boot
  if (window.kledInitLangSelect) window.kledInitLangSelect();
  if (window.kledGetLang) {
    try {
      await fetch('/api/lang', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ lang: window.kledGetLang() }) });
    } catch (e) { /* ignore */ }
  }
  const savedUI = restoreUI();
  loadUnifiedFonts();
  document.querySelectorAll('input[type="range"]').forEach(updateRangeFill);
  if (location.hash && document.querySelector('#tabs .tab[data-t="' + location.hash.slice(1) + '"]')) {
    document.querySelector('#tabs .tab[data-t="' + location.hash.slice(1) + '"]').click();
  } else if (savedUI && savedUI.tab) {
    const sb = document.querySelector('#tabs .tab[data-t="' + savedUI.tab + '"]');
    if (sb) sb.click();
  }
  loadHardwareUi();
  applyPreviewBrightness();
  refreshStatus();
  setInterval(refreshStatus, 5000);
  requestTextPreview(true);
  loadClockPrefs().then(() => loadClocks());
  updateClockPreviewLoop();
  timerPoll();
  setInterval(timerPoll, 1000);
  setInterval(() => { const a = document.querySelector('#tabs .tab.active'); if (a && a.dataset.t === 'timer' && TIMER.status.fired) fetchTimerPreview(); }, 250);
  loadPresets();
  setInterval(presetPoll, 1000);
  loadScenes();
  pollLive();
  refreshModeStatus();
  setInterval(refreshModeStatus, 1500);
  setInterval(reminderPoll, 1500);
  setInterval(alarmPoll, 2500);
  setInterval(slPoll, 4000);
  addLog('ready');
})();
