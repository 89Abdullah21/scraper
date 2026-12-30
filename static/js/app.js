/* Cartograph — Catalog studio frontend (vanilla JS SPA, no build step). */
(function () {
  'use strict';

  /* ======================================================================
     Constants & helpers
     ====================================================================== */

  const STATUS_LABEL = { queued: 'Queued', running: 'Running', completed: 'Completed', failed: 'Failed', cancelled: 'Cancelled' };
  const PHASE_LABEL = { queued: 'Queued', detect: 'Detecting', discover: 'Discovering', catalog: 'Reading catalog', crawl: 'Crawling pages', done: 'Completed', failed: 'Failed', cancelled: 'Cancelled' };
  const PLATFORM_LABEL = { shopify: 'Shopify', woocommerce: 'WooCommerce', generic: 'Generic HTML' };
  const METHOD_LABEL = { products_json: 'Shopify Products JSON', store_api: 'WooCommerce Store API', html: 'HTML / JSON-LD crawl' };
  const CONFIDENCE_LABEL = { high: 'High', medium: 'Medium', low: 'Low' };

  const ESC_MAP = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, (c) => ESC_MAP[c]);
  }

  function $(id) { return document.getElementById(id); }

  function setText(id, text) {
    const el = document.getElementById(id);
    if (el) el.textContent = text;
  }

  function rawHttpUrl(url) {
    const s = String(url == null ? '' : url).trim();
    return /^https?:\/\//i.test(s) ? s : '';
  }

  function safeHref(url) {
    const s = rawHttpUrl(url);
    return s ? esc(s) : '#';
  }

  function rawImgUrl(url) {
    const s = String(url == null ? '' : url).trim();
    return /^https?:\/\//i.test(s) || /^data:image\//i.test(s) ? s : '';
  }

  function fmtInt(n) {
    const num = Number(n);
    if (!isFinite(num)) return '0';
    return num.toLocaleString('en-US');
  }

  function fmtMoney(value, currency) {
    if (value == null || value === '' || isNaN(Number(value))) return '—';
    const num = Number(value);
    const code = String(currency || '').toUpperCase();
    if (/^[A-Z]{3}$/.test(code)) {
      try {
        return new Intl.NumberFormat(undefined, { style: 'currency', currency: code, minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(num);
      } catch (e) { /* fall through to plain formatting */ }
    }
    const formatted = num.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    return code ? code + ' ' + formatted : formatted;
  }

  function fmtPriceRange(price, priceMax, currency) {
    if (price == null) return '—';
    if (priceMax != null && Number(priceMax) > Number(price)) {
      return fmtMoney(price, currency) + ' – ' + fmtMoney(priceMax, currency);
    }
    return fmtMoney(price, currency);
  }

  function parseDate(iso) {
    if (!iso) return null;
    const d = new Date(iso);
    return isNaN(d.getTime()) ? null : d;
  }

  function fmtDate(iso, withTime) {
    const d = parseDate(iso);
    if (!d) return '—';
    const opts = { day: 'numeric', month: 'short', year: 'numeric' };
    if (withTime !== false) { opts.hour = '2-digit'; opts.minute = '2-digit'; }
    return d.toLocaleString(undefined, opts);
  }

  function fmtRelative(iso) {
    const d = parseDate(iso);
    if (!d) return '';
    const diff = Math.max(0, (Date.now() - d.getTime()) / 1000);
    if (diff < 45) return 'just now';
    if (diff < 3600) return Math.round(diff / 60) + 'm ago';
    if (diff < 86400) return Math.round(diff / 3600) + 'h ago';
    if (diff < 86400 * 7) return Math.round(diff / 86400) + 'd ago';
    return fmtDate(iso, false);
  }

  function fmtElapsed(seconds) {
    if (seconds == null || isNaN(Number(seconds))) return '—';
    const s = Math.max(0, Math.floor(Number(seconds)));
    if (s < 60) return s + 's';
    const m = Math.floor(s / 60), r = s % 60;
    if (m < 60) return m + 'm ' + r + 's';
    return Math.floor(m / 60) + 'h ' + (m % 60) + 'm';
  }

  function elapsedSeconds(job) {
    const start = parseDate(job.started_at || job.created_at);
    if (!start) return 0;
    const end = parseDate(job.finished_at) || new Date();
    return Math.max(0, (end.getTime() - start.getTime()) / 1000);
  }

  function isActive(status) { return status === 'queued' || status === 'running'; }

  // Number of products known to be stored so far (progress counter and DB count may briefly disagree).
  function foundCount(data) {
    if (!data) return 0;
    const p = data.progress || {};
    return Math.max(Number(p.found || 0), Number(data.product_count || 0));
  }

  function stockLabel(status, inStock) {
    if (status === 'in_stock') return 'In stock';
    if (status === 'out_of_stock') return 'Out of stock';
    if (status === 'on_backorder') return 'Backorder';
    if (inStock === true) return 'In stock';
    if (inStock === false) return 'Out of stock';
    return 'Stock unknown';
  }

  function stockClass(status, inStock) {
    if (status && ['in_stock', 'out_of_stock', 'on_backorder', 'unknown'].includes(status)) return status;
    if (inStock === true) return 'in_stock';
    if (inStock === false) return 'out_of_stock';
    return 'unknown';
  }

  function methodLabel(job) {
    return job.method_label || METHOD_LABEL[job.method] || 'HTML / JSON-LD crawl';
  }

  function platformLabel(job) {
    return job.platform_label || PLATFORM_LABEL[job.platform] || 'Store';
  }

  function thumbHtml(url, alt, extraClass) {
    const src = rawImgUrl(url);
    const cls = 'thumb' + (extraClass ? ' ' + extraClass : '');
    if (!src) return '<span class="' + cls + ' img-broken" aria-hidden="true"></span>';
    return '<span class="' + cls + '"><img src="' + esc(src) + '" alt="' + esc(alt || '') + '" loading="lazy" decoding="async" referrerpolicy="no-referrer"></span>';
  }

  /* ======================================================================
     Icons (inline SVG, no external assets)
     ====================================================================== */

  const ICONS = {
    compass: '<circle cx="12" cy="12" r="9"/><path d="m15.6 8.4-2.1 5.1-5.1 2.1 2.1-5.1z"/>',
    plus: '<path d="M12 5v14M5 12h14"/>',
    history: '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/><path d="M12 7v5l3 2"/>',
    book: '<path d="M2 4h7a3 3 0 0 1 3 3v13a2 2 0 0 0-2-2H2z"/><path d="M22 4h-7a3 3 0 0 0-3 3v13a2 2 0 0 1 2-2h8z"/>',
    search: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.2-3.2"/>',
    arrowRight: '<path d="M5 12h14M13 6l6 6-6 6"/>',
    arrowLeft: '<path d="M19 12H5M11 6l-6 6 6 6"/>',
    download: '<path d="M12 3v12M7 10l5 5 5-5"/><path d="M4 19h16"/>',
    trash: '<path d="M4 7h16M10 11v6M14 11v6"/><path d="M6 7l1 13h10l1-13M9 7V4h6v3"/>',
    refresh: '<path d="M21 12a9 9 0 0 1-15.5 6.2L3 16"/><path d="M3 21v-5h5"/><path d="M3 12a9 9 0 0 1 15.5-6.2L21 8"/><path d="M21 3v5h-5"/>',
    x: '<path d="M6 6l12 12M18 6 6 18"/>',
    external: '<path d="M14 4h6v6M20 4l-9 9"/><path d="M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/>',
    check: '<path d="m5 12 5 5 9-10"/>',
    alert: '<path d="M12 3 2.5 20h19z"/><path d="M12 9v5M12 17.5v.01"/>',
    info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8v.01"/>',
    package: '<path d="m12 3 9 5v8l-9 5-9-5V8z"/><path d="m3 8 9 5 9-5M12 13v8"/>',
    tag: '<path d="M3 12V4a1 1 0 0 1 1-1h8l9 9-9 9z"/><circle cx="7.5" cy="7.5" r="1.3"/>',
    chevronRight: '<path d="m9 5 7 7-7 7"/>',
    copy: '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a2 2 0 0 1 2-2h9"/>',
    image: '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="9" cy="10" r="2"/><path d="m21 15-5-5-9 9"/>',
    shield: '<path d="M12 3 5 6v6c0 4.5 3 7.7 7 9 4-1.3 7-4.5 7-9V6z"/><path d="m9 12 2 2 4-4"/>',
    sliders: '<path d="M4 6h10M18 6h2M4 12h4M12 12h8M4 18h12M20 18h0"/><circle cx="16" cy="6" r="2"/><circle cx="10" cy="12" r="2"/><circle cx="18" cy="18" r="2"/>',
    store: '<path d="M4 10v10h16V10"/><path d="M3 10l1.5-5h15L21 10a3 3 0 0 1-6 0 3 3 0 0 1-6 0 3 3 0 0 1-6 0z"/><path d="M9 20v-5h6v5"/>',
    globe: '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/>',
    layers: '<path d="m12 3 9 5-9 5-9-5z"/><path d="m3 12.5 9 5 9-5"/>',
    zap: '<path d="M13 2 4 14h7l-1 8 9-12h-7z"/>',
    clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    code: '<path d="m8 7-5 5 5 5M16 7l5 5-5 5M14 4l-4 16"/>',
    filter: '<path d="M3 5h18l-7 8v6l-4 2v-8z"/>',
  };

  function icon(name, size, cls) {
    const s = size || 18;
    const body = ICONS[name] || '';
    return '<svg class="ic' + (cls ? ' ' + cls : '') + '" width="' + s + '" height="' + s + '" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + body + '</svg>';
  }

  /* ======================================================================
     Toasts & API
     ====================================================================== */

  function toast(message, type) {
    const root = $('toasts');
    if (!root) return;
    const kind = type || 'info';
    const el = document.createElement('div');
    el.className = 'toast toast-' + kind;
    el.setAttribute('role', kind === 'error' ? 'alert' : 'status');
    const ic = kind === 'error' ? 'alert' : kind === 'warn' ? 'alert' : kind === 'success' ? 'check' : 'info';
    el.innerHTML = icon(ic, 18) + '<span></span>';
    el.querySelector('span').textContent = message;
    root.appendChild(el);
    while (root.children.length > 4) root.removeChild(root.firstElementChild);
    setTimeout(() => {
      el.classList.add('is-leaving');
      setTimeout(() => el.remove(), 230);
    }, kind === 'error' ? 6500 : 4000);
  }

  async function api(path, options) {
    const opts = options || {};
    const init = { method: opts.method || 'GET', headers: {} };
    if (opts.body !== undefined) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(opts.body);
    }
    let res;
    try {
      res = await fetch(path, init);
    } catch (e) {
      throw new Error('Could not reach the Cartograph server. Is it still running?');
    }
    let data = null;
    try { data = await res.json(); } catch (e) { data = null; }
    if (!res.ok) {
      const err = new Error((data && data.error) || ('Request failed (HTTP ' + res.status + ').'));
      err.code = data && data.code;
      err.status = res.status;
      throw err;
    }
    return data;
  }

  /* ======================================================================
     State
     ====================================================================== */

  const state = {
    route: { name: 'new' },
    overview: { total_products: 0, total_jobs: 0, active_jobs: 0, completed_jobs: 0, failed_jobs: 0 },
    job: null,
    drawer: { open: false, productId: null, product: null, loading: false, error: null, tab: 'overview', imageIndex: 0, seq: 0, lastFocus: null },
  };

  const newState = {
    url: '',
    platform: 'auto',
    detecting: false,
    detectingKey: '',
    detection: null,
    detectionKey: '',
    detectError: null,
    detectErrorKey: '',
    starting: false,
    options: { max_products: '', delay: 0.4, fetch_variations: true, include_out_of_stock: true, respect_robots: true, user_agent: '' },
    examples: [
      { url: 'box2pac.com', label: 'box2pac.com', tag: 'WooCommerce · MY' },
      { url: 'woocommerce.com', label: 'woocommerce.com', tag: 'WooCommerce' },
      { url: 'allbirds.com', label: 'allbirds.com', tag: 'Shopify' },
    ],
  };

  const historyState = { jobs: null, loading: false, error: null, filter: 'all' };

  function currentDetectKey() {
    return (newState.url || '').trim() + '|' + (newState.platform || 'auto');
  }

  /* ======================================================================
     Sidebar overview
     ====================================================================== */

  // True when the backend runs jobs inside the request (serverless / Vercel).
  function inlineMode() {
    return !!(state.overview && state.overview.inline_jobs);
  }

  async function refreshOverview() {
    try {
      const data = await api('/api/overview');
      state.overview = data;
      paintOverview();
    } catch (e) { /* sidebar stats are non-critical */ }
  }

  function paintOverview() {
    const o = state.overview || {};
    setText('side-products', o.total_products != null ? fmtInt(o.total_products) : '—');
    setText('side-jobs', o.total_jobs != null ? fmtInt(o.total_jobs) : '—');
    const badge = $('nav-job-count');
    if (badge) {
      if (o.total_jobs > 0) {
        badge.hidden = false;
        badge.textContent = o.total_jobs > 99 ? '99+' : String(o.total_jobs);
      } else {
        badge.hidden = true;
      }
    }
    const modeEl = $('side-mode');
    if (modeEl) {
      if (o.inline_jobs) {
        modeEl.hidden = false;
        modeEl.innerHTML = '<strong>Serverless mode</strong>Each scrape finishes inside one request; job history is temporary on this host.';
      } else {
        modeEl.hidden = true;
      }
    }
  }

  /* ======================================================================
     New scrape view
     ====================================================================== */

  function renderNew(app) {
    const o = newState.options;
    const opt = (value, label, ic) => '<label class="pill-opt"><input type="radio" name="platform" value="' + value + '"' + (newState.platform === value ? ' checked' : '') + '><span class="pill-ic">' + icon(ic, 14) + '</span>' + label + '</label>';
    const exampleChips = newState.examples.map((ex) =>
      '<button type="button" class="example-chip" data-example-url="' + esc(ex.url) + '">' + esc(ex.label) + '<span>' + esc(ex.tag) + '</span></button>'
    ).join('');

    app.innerHTML =
      '<section class="view view-new">' +
        '<header class="hero">' +
          '<p class="eyebrow"><span class="dot"></span>Local catalog studio</p>' +
          '<h1>Turn any storefront into a <em>clean, structured</em> catalog.</h1>' +
          '<p class="lede">Cartograph reads Shopify and WooCommerce stores directly — with a careful HTML fallback for everything else — and hands you products, variants, prices and imagery as CSV, Excel or JSON.</p>' +
        '</header>' +

        '<form class="card form-card" id="scrape-form" novalidate autocomplete="off">' +
          '<label class="field-label" for="url-input">Store URL</label>' +
          '<div class="url-row">' +
            '<div class="url-field">' + icon('globe', 18) +
              '<input id="url-input" name="url" type="text" inputmode="url" spellcheck="false" placeholder="https://your-store.com" value="' + esc(newState.url) + '" aria-describedby="url-hint">' +
            '</div>' +
            '<button class="btn btn-lime btn-lg" id="analyze-btn" type="submit">Analyze store ' + icon('arrowRight', 18) + '</button>' +
          '</div>' +
          '<div class="platform-row">' +
            '<span class="micro-label">Platform</span>' +
            '<div class="pills" role="radiogroup" aria-label="Platform">' +
              opt('auto', 'Auto-detect', 'compass') +
              opt('shopify', 'Shopify', 'zap') +
              opt('woocommerce', 'WooCommerce', 'store') +
              opt('generic', 'Generic HTML', 'code') +
            '</div>' +
          '</div>' +
          '<div class="examples"><span class="micro-label">Try one</span>' + exampleChips + '</div>' +
        '</form>' +

        '<div id="detect-slot" class="detect-slot" aria-live="polite"></div>' +

        '<div class="new-columns">' +
          '<form class="card options-card" id="options-form" novalidate autocomplete="off">' +
            '<div class="card-head"><h2 class="section-title">Run settings</h2><span class="micro-label">Tune the crawl</span></div>' +
            '<div class="options-grid">' +
              '<div class="field">' +
                '<label for="opt-max">Max products</label>' +
                '<input id="opt-max" type="number" min="0" max="10000" step="1" placeholder="0 = entire catalog" value="' + esc(o.max_products) + '">' +
                '<span class="field-hint">Leave blank or 0 to collect the whole catalog. Hard cap: 10,000 per job.</span>' +
              '</div>' +
              '<div class="field">' +
                '<label for="opt-delay">Crawl delay (seconds)</label>' +
                '<input id="opt-delay" type="number" min="0" max="30" step="0.1" value="' + esc(o.delay) + '">' +
                '<span class="field-hint">Pause between requests. robots.txt crawl-delay is honoured if larger.</span>' +
              '</div>' +
            '</div>' +
            '<div class="switch-list">' +
              '<label class="switch"><input type="checkbox" id="sw-outofstock"' + (o.include_out_of_stock ? ' checked' : '') + '><span class="switch-track"></span><span class="switch-text"><strong>Include out-of-stock products</strong><span>Keep products that are currently unavailable for purchase.</span></span></label>' +
              '<label class="switch"><input type="checkbox" id="sw-variations"' + (o.fetch_variations ? ' checked' : '') + '><span class="switch-track"></span><span class="switch-text"><strong>Fetch variant details from product pages</strong><span>WooCommerce variable products are enriched by reading their embedded variation data. Slower, but gives per-variant prices, SKUs and stock.</span></span></label>' +
              '<label class="switch"><input type="checkbox" id="sw-robots"' + (o.respect_robots ? ' checked' : '') + '><span class="switch-track"></span><span class="switch-text"><strong>Respect robots.txt</strong><span>Follow robots rules and sitemaps. Strongly recommended — only turn off if you have permission to scrape the store.</span></span></label>' +
            '</div>' +
            '<details class="adv"><summary>Advanced</summary><div class="adv-body"><div class="field"><label for="opt-ua">Custom User-Agent (optional)</label><input id="opt-ua" type="text" maxlength="300" spellcheck="false" placeholder="Leave blank for the default Cartograph user agent" value="' + esc(o.user_agent) + '"></div></div></details>' +
            '<div class="options-foot">' +
              '<button class="btn btn-lime btn-lg" id="start-btn" type="submit">Start scraping ' + icon('arrowRight', 18) + '</button>' +
              '<p class="start-hint" id="start-hint">We\'ll analyze the store first if you haven\'t already. Jobs run in the background, so you can leave this page.</p>' +
            '</div>' +
          '</form>' +

          '<section class="card recent-card" aria-label="Recent scrapes">' +
            '<div class="card-head"><h2 class="section-title">Recent scrapes</h2><a class="link-more" href="#/history">View all ' + icon('arrowRight', 14) + '</a></div>' +
            '<div id="recent-body"><p class="recent-empty"><span class="spinner"></span> Loading recent jobs…</p></div>' +
          '</section>' +
        '</div>' +

        '<div class="platform-cards">' +
          '<article class="pcard"><div class="pcard-top"><span class="pcard-icon">' + icon('zap', 19) + '</span><span class="pcard-tag">Fast · official feed</span></div><h3>Shopify</h3><p>Pages through the public <code>/products.json</code> feed for complete variants, options, inventory flags, tags and imagery. If the feed is blocked, Cartograph falls back to a polite HTML crawl of the product sitemap.</p></article>' +
          '<article class="pcard"><div class="pcard-top"><span class="pcard-icon">' + icon('store', 19) + '</span><span class="pcard-tag">Rich variants</span></div><h3>WooCommerce</h3><p>Reads the Store API in batches of 100, then opens variable product pages to pull their embedded variation data — per-variant prices, SKUs, stock, images and dimensions. Falls back to product sitemaps when the API is disallowed.</p></article>' +
          '<article class="pcard"><div class="pcard-top"><span class="pcard-icon">' + icon('globe', 19) + '</span><span class="pcard-tag">Best effort</span></div><h3>Generic HTML</h3><p>Discovers product URLs from sitemaps and reads JSON-LD, microdata and Open Graph from each page. Works on many custom storefronts; variant detail depends on how much structured data the store publishes.</p></article>' +
        '</div>' +
      '</section>';

    bindNew();
    renderDetectSlot();
    updateAnalyzeButton();
    updateStartButton();
    loadRecent();
  }

  function bindNew() {
    const form = $('scrape-form');
    if (form) form.addEventListener('submit', (event) => { event.preventDefault(); analyzeStore(); });

    const urlInput = $('url-input');
    if (urlInput) {
      urlInput.addEventListener('input', () => {
        newState.url = urlInput.value;
        renderDetectSlot();
      });
    }

    document.querySelectorAll('input[name="platform"]').forEach((radio) => {
      radio.addEventListener('change', () => {
        if (radio.checked) newState.platform = radio.value;
        renderDetectSlot();
      });
    });

    document.querySelectorAll('[data-example-url]').forEach((btn) => {
      btn.addEventListener('click', () => {
        newState.url = btn.dataset.exampleUrl;
        newState.platform = 'auto';
        const inp = $('url-input');
        if (inp) { inp.value = newState.url; inp.focus(); }
        const auto = document.querySelector('input[name="platform"][value="auto"]');
        if (auto) auto.checked = true;
        renderDetectSlot();
        analyzeStore();
      });
    });

    const optionsForm = $('options-form');
    if (optionsForm) optionsForm.addEventListener('submit', (event) => { event.preventDefault(); startJob(); });

    const bindValue = (id, key, isCheckbox) => {
      const el = $(id);
      if (!el) return;
      el.addEventListener(isCheckbox ? 'change' : 'input', () => {
        newState.options[key] = isCheckbox ? el.checked : el.value;
      });
    };
    bindValue('opt-max', 'max_products', false);
    bindValue('opt-delay', 'delay', false);
    bindValue('opt-ua', 'user_agent', false);
    bindValue('sw-outofstock', 'include_out_of_stock', true);
    bindValue('sw-variations', 'fetch_variations', true);
    bindValue('sw-robots', 'respect_robots', true);
  }

  function updateAnalyzeButton() {
    const btn = $('analyze-btn');
    if (!btn) return;
    const key = currentDetectKey();
    const busy = newState.detecting && newState.detectingKey === key;
    btn.disabled = busy;
    btn.innerHTML = busy ? '<span class="spinner"></span> Analyzing…' : 'Analyze store ' + icon('arrowRight', 18);
  }

  function updateStartButton() {
    const btn = $('start-btn');
    if (!btn) return;
    btn.disabled = newState.starting;
    if (newState.starting) {
      const waiting = newState.detecting && newState.detectingKey === currentDetectKey();
      btn.innerHTML = '<span class="spinner"></span> ' + (waiting ? 'Analyzing store…' : inlineMode() ? 'Scraping…' : 'Starting job…');
    } else {
      btn.innerHTML = 'Start scraping ' + icon('arrowRight', 18);
    }
  }

  function detectResultHtml(d) {
    let method = METHOD_LABEL[d.method] || d.method || 'HTML crawl';
    if (d.method === 'html') {
      method = d.platform === 'generic' ? 'HTML crawl · JSON-LD / microdata' : 'HTML crawl · sitemap + product pages';
    }
    const est = d.estimated_products == null ? 'Not published' : fmtInt(d.estimated_products) + ' products';
    const notes = (d.notes || []).map((n) => '<div class="notice notice-info">' + icon('info', 16) + '<span>' + esc(n) + '</span></div>').join('');
    const warnings = (d.warnings || []).map((w) => '<div class="notice notice-warn">' + icon('alert', 16) + '<span>' + esc(w) + '</span></div>').join('');
    const notesHtml = notes || warnings ? '<div class="detect-notes">' + notes + warnings + '</div>' : '';
    return '<div class="card detect-card">' +
      '<div class="detect-head">' +
        '<div><p class="eyebrow small">Detection result</p><h2>' + esc(d.store_name || d.domain || 'Store') + '</h2><p class="detect-url">' + esc(d.store_url || d.input_url || '') + '</p></div>' +
        '<span class="badge badge-platform">' + esc(d.platform_label || PLATFORM_LABEL[d.platform] || d.platform || 'Store') + '</span>' +
      '</div>' +
      '<dl class="detect-grid">' +
        '<div><dt>Collection method</dt><dd>' + esc(method) + '</dd></div>' +
        '<div><dt>Estimated catalog</dt><dd>' + esc(est) + '</dd></div>' +
        '<div><dt>Currency</dt><dd>' + esc(d.currency || 'Not declared') + '</dd></div>' +
        '<div><dt>Confidence</dt><dd>' + esc(CONFIDENCE_LABEL[d.confidence] || d.confidence || '—') + '</dd></div>' +
      '</dl>' + notesHtml +
    '</div>';
  }

  function renderDetectSlot() {
    const slot = $('detect-slot');
    if (!slot) return;
    const key = currentDetectKey();
    if (newState.detecting && newState.detectingKey === key) {
      slot.innerHTML = '<div class="detect-pending"><span class="spinner"></span><span>Inspecting the storefront — checking platform signals and robots.txt…</span></div>';
      return;
    }
    if (newState.detection && newState.detectionKey === key) {
      slot.innerHTML = detectResultHtml(newState.detection);
      return;
    }
    if (newState.detectError && newState.detectErrorKey === key) {
      slot.innerHTML = '<div class="banner banner-error" role="alert"><span class="banner-icon">' + icon('alert', 18) + '</span><div class="banner-body"><h3>Couldn\'t analyze this store</h3><p>' + esc(newState.detectError) + '</p><p class="small" style="margin-top:6px;opacity:.85">Check the URL and try again. Only disable “Respect robots.txt” if you have permission to scrape the site.</p></div></div>';
      return;
    }
    slot.innerHTML = '';
  }

  let detectSeq = 0;

  async function analyzeStore(opts) {
    const options = opts || {};
    const url = (newState.url || '').trim();
    if (!url) {
      toast('Enter a store URL first.', 'warn');
      const inp = $('url-input');
      if (inp) inp.focus();
      return false;
    }
    const key = url + '|' + (newState.platform || 'auto');
    const seq = ++detectSeq;
    newState.detecting = true;
    newState.detectingKey = key;
    newState.detectError = null;
    newState.detectErrorKey = '';
    newState.detection = null;
    newState.detectionKey = '';
    if (state.route.name === 'new') { renderDetectSlot(); updateAnalyzeButton(); updateStartButton(); }

    let ok = false;
    try {
      const data = await api('/api/detect', {
        method: 'POST',
        body: { url: url, platform: newState.platform || 'auto', respect_robots: !!newState.options.respect_robots },
      });
      if (seq === detectSeq) {
        newState.detection = data;
        newState.detectionKey = key;
        ok = true;
      }
    } catch (err) {
      if (seq === detectSeq) {
        newState.detectError = err.message || 'Detection failed.';
        newState.detectErrorKey = key;
      }
      if (!options.silent) toast(err.message || 'Detection failed.', 'error');
    } finally {
      if (seq === detectSeq) {
        newState.detecting = false;
        if (state.route.name === 'new') { renderDetectSlot(); updateAnalyzeButton(); updateStartButton(); }
      }
    }
    return ok;
  }

  async function startJob() {
    if (newState.starting) return;
    const url = (newState.url || '').trim();
    if (!url) {
      toast('Enter a store URL first.', 'warn');
      const inp = $('url-input');
      if (inp) inp.focus();
      return;
    }
    newState.starting = true;
    updateStartButton();
    try {
      const key = currentDetectKey();
      const haveDetection = newState.detectionKey === key && newState.detection;
      if (!haveDetection) {
        const ok = await analyzeStore({ silent: true });
        if (!ok) {
          const keyNow = currentDetectKey();
          const msg = (newState.detectError && newState.detectErrorKey === keyNow)
            ? newState.detectError
            : 'Could not analyze that store. Check the URL and try again.';
          toast(msg, 'error');
          return;
        }
      }
      const o = newState.options;
      const body = {
        url: url,
        platform: newState.platform || 'auto',
        max_products: o.max_products === '' ? 0 : Number(o.max_products),
        delay: o.delay === '' ? 0.4 : Number(o.delay),
        fetch_variations: !!o.fetch_variations,
        include_out_of_stock: !!o.include_out_of_stock,
        respect_robots: !!o.respect_robots,
      };
      if (o.user_agent && o.user_agent.trim()) body.user_agent = o.user_agent.trim();
      if (inlineMode()) toast('Scraping on the server — this can take a moment.', 'info');
      const job = await api('/api/jobs', { method: 'POST', body: body });
      newState.starting = false;
      announceJobStart(job, 'Scrape started — running in the background.');
      location.hash = '#/jobs/' + job.id;
    } catch (err) {
      toast(err.message || 'Could not start the job.', 'error');
    } finally {
      if (newState.starting) {
        newState.starting = false;
        if (state.route.name === 'new') { renderDetectSlot(); updateAnalyzeButton(); updateStartButton(); }
      }
    }
  }

  // Background jobs come back "queued"; serverless (inline) jobs are already
  // finished by the time POST returns, so announce their real outcome.
  function announceJobStart(job, queuedMessage) {
    const st = job && job.status;
    if (st === 'completed') toast('Scrape completed.', 'success');
    else if (st === 'failed') toast(job.error || 'Scrape failed — see the log for details.', 'error');
    else if (st === 'cancelled') toast('Scrape stopped early — partial results are kept.', 'info');
    else toast(queuedMessage, 'success');
  }

  async function loadRecent() {
    const body = $('recent-body');
    if (!body) return;
    try {
      const data = await api('/api/jobs?limit=5');
      if (state.route.name !== 'new') return;
      const jobs = data.jobs || [];
      if (!jobs.length) {
        body.innerHTML = '<p class="recent-empty">No scrapes yet. Analyze a store above to run your first job.</p>';
        return;
      }
      body.innerHTML = '<div class="recent-list">' + jobs.map((j) => {
        const st = j.status || 'queued';
        const found = Number((j.stats && j.stats.products) || (j.progress && j.progress.found) || 0);
        const platIcon = j.platform === 'shopify' ? 'zap' : j.platform === 'woocommerce' ? 'store' : 'globe';
        return '<a class="recent-item" href="#/jobs/' + encodeURIComponent(j.id) + '">' +
          '<span class="recent-dot">' + icon(platIcon, 17) + '</span>' +
          '<span class="recent-main"><span class="recent-name">' + esc(j.store_name || j.domain || j.url) + '</span>' +
          '<span class="recent-meta">' + esc(platformLabel(j)) + ' · ' + fmtInt(found) + ' product' + (found === 1 ? '' : 's') + ' · ' + esc(methodLabel(j)) + '</span></span>' +
          '<span class="recent-side"><span class="pill st-' + esc(st) + '">' + esc(STATUS_LABEL[st] || st) + '</span><span class="recent-time">' + esc(fmtRelative(j.created_at)) + '</span></span>' +
        '</a>';
      }).join('') + '</div>';
    } catch (err) {
      if (state.route.name !== 'new') return;
      body.innerHTML = '<p class="recent-empty">Couldn\'t load recent jobs. ' + esc(err.message || '') + '</p>';
    }
  }

  /* ======================================================================
     History view
     ====================================================================== */

  const HISTORY_FILTERS = [
    ['all', 'All'],
    ['completed', 'Completed'],
    ['running', 'Active'],
    ['failed', 'Failed'],
    ['cancelled', 'Cancelled'],
  ];

  function historySkeleton() {
    let rows = '';
    for (let i = 0; i < 4; i++) {
      rows += '<div class="sk-row" aria-hidden="true"><span class="skeleton" style="width:38px;height:38px;border-radius:11px"></span><span class="skeleton" style="flex:1;height:14px;max-width:280px"></span><span class="skeleton" style="width:78px;height:22px;border-radius:999px"></span></div>';
    }
    return rows;
  }

  function renderHistory(app) {
    historyState.jobs = null;
    historyState.error = null;
    historyState.loading = true;
    historyState.filter = 'all';
    app.innerHTML =
      '<section class="view view-history">' +
        '<header class="page-head">' +
          '<div><p class="eyebrow"><span class="dot"></span>Archive</p><h1>Job history</h1><p class="lede small">Every scrape you\'ve run, saved locally on this machine.</p></div>' +
          '<a class="btn btn-primary" href="#/new">' + icon('plus', 18) + ' New scrape</a>' +
        '</header>' +
        '<div class="filter-row" id="history-filters" role="group" aria-label="Filter jobs by status"></div>' +
        '<div class="card table-card" id="history-body">' + historySkeleton() + '</div>' +
      '</section>';
    loadHistory();
  }

  async function loadHistory() {
    const body = $('history-body');
    if (!body) return;
    historyState.loading = true;
    historyState.error = null;
    body.innerHTML = historySkeleton();
    try {
      const data = await api('/api/jobs?limit=100');
      if (state.route.name !== 'history') return;
      historyState.jobs = data.jobs || [];
      historyState.loading = false;
      paintHistory();
    } catch (err) {
      if (state.route.name !== 'history') return;
      historyState.loading = false;
      historyState.error = err.message || 'Request failed.';
      body.innerHTML = '<div class="empty"><div class="empty-icon">' + icon('alert', 24) + '</div><h3>Couldn\'t load job history</h3><p>' + esc(historyState.error) + '</p><button type="button" class="btn btn-secondary" data-action="reload-history">' + icon('refresh', 16) + ' Try again</button></div>';
    }
  }

  function historyRowHtml(j) {
    const st = j.status || 'queued';
    const active = isActive(st);
    const found = Number((j.stats && j.stats.products) || (j.progress && j.progress.found) || 0);
    const platIcon = j.platform === 'shopify' ? 'zap' : j.platform === 'woocommerce' ? 'store' : 'globe';
    const href = '#/jobs/' + encodeURIComponent(j.id);
    return '<div class="hrow">' +
      '<div class="h-store"><span class="h-store-icon">' + icon(platIcon, 17) + '</span><div class="h-store-text"><a class="h-store-name" href="' + href + '" title="' + esc(j.store_name || j.url) + '">' + esc(j.store_name || j.domain || j.url) + '</a><div class="h-store-url">' + esc(j.url || '') + '</div></div></div>' +
      '<div class="h-platform">' + esc(platformLabel(j)) + '</div>' +
      '<div><span class="pill st-' + esc(st) + '">' + esc(STATUS_LABEL[st] || st) + '</span></div>' +
      '<div class="h-num" title="' + fmtInt(found) + ' products collected">' + fmtInt(found) + '</div>' +
      '<div class="h-date" title="' + esc(fmtDate(j.created_at)) + '">' + esc(fmtRelative(j.created_at)) + '</div>' +
      '<div class="h-actions"><a class="btn btn-secondary btn-sm" href="' + href + '">Open</a><button type="button" class="icon-btn" data-action="delete-history" data-id="' + esc(j.id) + '" aria-label="Delete job" title="' + (active ? 'Cancel the job before deleting' : 'Delete job') + '"' + (active ? ' disabled' : '') + '>' + icon('trash', 15) + '</button></div>' +
    '</div>';
  }

  function paintHistory() {
    const filtersEl = $('history-filters');
    const body = $('history-body');
    if (!filtersEl || !body) return;
    const jobs = historyState.jobs || [];
    const counts = {
      all: jobs.length,
      completed: jobs.filter((j) => j.status === 'completed').length,
      running: jobs.filter((j) => isActive(j.status)).length,
      failed: jobs.filter((j) => j.status === 'failed').length,
      cancelled: jobs.filter((j) => j.status === 'cancelled').length,
    };
    filtersEl.innerHTML = HISTORY_FILTERS.map(([key, label]) =>
      '<button type="button" class="filter-chip' + (historyState.filter === key ? ' is-active' : '') + '" data-action="history-filter" data-filter="' + key + '" aria-pressed="' + (historyState.filter === key ? 'true' : 'false') + '">' + label + ' <span>' + fmtInt(counts[key]) + '</span></button>'
    ).join('');

    const filter = historyState.filter;
    const filtered = filter === 'all' ? jobs : filter === 'running' ? jobs.filter((j) => isActive(j.status)) : jobs.filter((j) => j.status === filter);

    if (!filtered.length) {
      const isFiltered = filter !== 'all';
      body.innerHTML = '<div class="empty"><div class="empty-icon">' + icon(isFiltered ? 'filter' : 'package', 24) + '</div><h3>' + (isFiltered ? 'No ' + esc(filter === 'running' ? 'active' : filter) + ' jobs' : 'No scrapes yet') + '</h3><p>' + (isFiltered ? 'Try another status filter, or start a new scrape.' : 'Run your first scrape and it will show up here with its products and exports.') + '</p><a class="btn btn-primary" href="#/new">' + icon('plus', 16) + ' New scrape</a></div>';
      return;
    }

    body.innerHTML =
      '<div class="hrow hrow-head" aria-hidden="true"><span>Store</span><span>Platform</span><span>Status</span><span>Products</span><span>Started</span><span></span></div>' +
      filtered.map(historyRowHtml).join('');
  }

  async function deleteHistoryJob(id, btn) {
    if (!id) return;
    if (!window.confirm('Delete this job and all the products it collected? This cannot be undone.')) return;
    if (btn) btn.disabled = true;
    try {
      await api('/api/jobs/' + encodeURIComponent(id), { method: 'DELETE' });
      toast('Job deleted.', 'success');
      historyState.jobs = (historyState.jobs || []).filter((j) => j.id !== id);
      paintHistory();
      refreshOverview();
    } catch (err) {
      toast(err.message || 'Could not delete the job.', 'error');
      if (btn) btn.disabled = false;
    }
  }

  /* ======================================================================
     Router
     ====================================================================== */

  function parseRoute() {
    const raw = (location.hash || '').replace(/^#\/?/, '');
    const pathPart = raw.split('?')[0];
    let parts;
    try {
      parts = pathPart.split('/').filter(Boolean).map(decodeURIComponent);
    } catch (e) {
      parts = pathPart.split('/').filter(Boolean);
    }
    if (parts[0] === 'history') return { name: 'history' };
    if (parts[0] === 'guide') return { name: 'guide' };
    if (parts[0] === 'jobs' && parts[1]) return { name: 'job', id: parts[1] };
    return { name: 'new' };
  }

  function paintNav(name) {
    const active = name === 'job' ? 'history' : name;
    document.querySelectorAll('[data-nav]').forEach((link) => {
      const on = link.dataset.nav === active;
      link.classList.toggle('is-active', on);
      if (on) link.setAttribute('aria-current', 'page'); else link.removeAttribute('aria-current');
    });
  }

  function teardownJob() {
    const job = state.job;
    if (job) {
      clearTimeout(job.pollTimer);
      if (job.products) clearTimeout(job.products.searchTimer);
      job.fetchToken++;
      job.productFetchSeq++;
    }
    closeDrawer();
    state.job = null;
  }

  function handleRoute() {
    const route = parseRoute();
    state.route = route;
    teardownJob();
    paintNav(route.name);
    window.scrollTo(0, 0);
    const app = $('app');
    if (!app) return;
    if (route.name === 'new') {
      document.title = 'New scrape — Cartograph';
      renderNew(app);
    } else if (route.name === 'history') {
      document.title = 'Job history — Cartograph';
      renderHistory(app);
    } else if (route.name === 'job') {
      document.title = 'Job — Cartograph';
      enterJob(route.id);
    } else {
      document.title = 'Field guide — Cartograph';
      renderGuide(app);
    }
  }

  /* ======================================================================
     Job detail view — loading, polling, live panel, stats
     ====================================================================== */

  function freshJobState(id) {
    return {
      id: id,
      data: null,
      logs: [],
      loading: true,
      error: null,
      pollTimer: null,
      fetchToken: 0,
      productFetchSeq: 0,
      productsLoadedFound: -1,
      exporting: null,
      products: {
        items: [], page: 1, per_page: 15, total: 0, pages: 0, categories: [],
        q: '', category: '', stock: 'all', sort: 'position',
        loading: false, error: null, initialized: false, searchTimer: null,
      },
    };
  }

  async function enterJob(id) {
    state.job = freshJobState(id);
    renderJobShell();
    await refreshJob(true);
  }

  function renderJobShell() {
    const app = $('app');
    const job = state.job;
    if (!app || !job) return;
    if (job.data) { renderJobView(); return; }
    if (job.error) {
      app.innerHTML = '<section class="view view-job"><div class="job-top"><a class="back-link" href="#/history">' + icon('arrowLeft', 16) + ' Job history</a></div><div class="card"><div class="empty"><div class="empty-icon">' + icon('alert', 24) + '</div><h3>Couldn\'t load this job</h3><p>' + esc(job.error) + '</p><button type="button" class="btn btn-secondary" data-action="retry-job">' + icon('refresh', 16) + ' Try again</button></div></div></section>';
      return;
    }
    app.innerHTML = '<section class="view view-job"><div class="job-top"><a class="back-link" href="#/history">' + icon('arrowLeft', 16) + ' Job history</a></div><div class="card live-card"><div class="live-head"><span class="spinner"></span><span class="live-msg">Loading job…</span></div><div class="progress indeterminate"><div class="progress-bar"></div></div></div></section>';
  }

  function schedulePoll(delay) {
    const job = state.job;
    if (!job) return;
    clearTimeout(job.pollTimer);
    job.pollTimer = setTimeout(() => {
      if (state.job === job && state.route.name === 'job') refreshJob(false);
    }, delay);
  }

  async function refreshJob(initial) {
    const job = state.job;
    if (!job) return;
    const id = job.id;
    const token = ++job.fetchToken;
    try {
      const data = await api('/api/jobs/' + encodeURIComponent(id) + '?log_limit=300');
      if (state.route.name !== 'job' || state.job !== job || token !== job.fetchToken) return;
      const prevStatus = job.data ? job.data.status : null;
      job.data = data;
      job.logs = data.logs || [];
      job.loading = false;
      job.error = null;
      const active = isActive(data.status);
      if (!prevStatus || (isActive(prevStatus) && !active)) {
        renderJobView();
        loadProducts(true);
        if (!active) {
          refreshOverview();
          if (prevStatus) {
            const collected = Number(data.product_count || 0);
            if (data.status === 'completed') {
              if (data.stats && data.stats.partial_reason) toast('Scrape completed with a partial catalog.', 'warn');
              else toast('Scrape completed.', 'success');
            } else if (data.status === 'failed') {
              if (collected > 0) toast('Scrape failed — ' + fmtInt(collected) + ' product' + (collected === 1 ? ' was' : 's were') + ' collected and are kept.', 'error');
              else toast('Scrape failed — see the log for details.', 'error');
            } else if (data.status === 'cancelled') {
              const timedOut = /time limit/i.test((data.progress && data.progress.message) || '');
              toast(timedOut ? 'Time limit reached. Partial results are kept.' : 'Scrape cancelled. Partial results are kept.', 'info');
            }
          }
        }
      } else if (active) {
        patchJobLive();
        if (foundCount(data) !== job.productsLoadedFound) loadProducts(false);
      }
      if (active) schedulePoll(800);
    } catch (err) {
      if (state.route.name !== 'job' || state.job !== job || token !== job.fetchToken) return;
      if (!job.data) {
        job.loading = false;
        job.error = err.message || 'Could not load the job.';
        renderJobShell();
      } else {
        schedulePoll(1800);
      }
    }
  }

  function actionsHtml(d) {
    const active = isActive(d.status);
    const canExport = Number(d.product_count || 0) > 0;
    const exporting = state.job ? state.job.exporting : null;
    const parts = [];
    if (active) {
      parts.push('<button type="button" class="btn btn-danger" data-action="cancel-job"' + (d.cancel_requested ? ' disabled' : '') + '>' + (d.cancel_requested ? '<span class="spinner"></span> Cancelling…' : icon('x', 16) + ' Cancel job') + '</button>');
    }
    const exportBtns = ['csv', 'xlsx', 'json'].map((fmt) => {
      const label = fmt === 'xlsx' ? 'Excel' : fmt.toUpperCase();
      const busy = exporting === fmt;
      return '<button type="button" class="btn btn-sm" data-action="export" data-format="' + fmt + '"' + (!canExport || exporting ? ' disabled' : '') + '>' + (busy ? '<span class="spinner"></span>' : '') + label + '</button>';
    }).join('');
    parts.push('<div class="export-group" role="group" aria-label="Export catalog"><span class="export-label">' + icon('download', 14) + ' Export</span>' + exportBtns + '</div>');
    if (!active) {
      parts.push('<button type="button" class="btn btn-secondary" data-action="rerun-job">' + icon('refresh', 16) + ' Run again</button>');
      parts.push('<button type="button" class="btn btn-ghost icon-danger" data-action="delete-job" aria-label="Delete job" title="Delete job">' + icon('trash', 16) + '</button>');
    }
    return parts.join('');
  }

  function renderJobView() {
    const job = state.job;
    const d = job && job.data;
    const app = $('app');
    if (!job || !d || !app) return;
    const active = isActive(d.status);
    document.title = (d.store_name || 'Job') + ' — Cartograph';
    const statusSlot = active ? livePanelHtml() : terminalStatusHtml(d);
    app.innerHTML =
      '<section class="view view-job">' +
        '<div class="job-top">' +
          '<a class="back-link" href="#/history">' + icon('arrowLeft', 16) + ' Job history</a>' +
          '<div class="job-actions">' + actionsHtml(d) + '</div>' +
        '</div>' +
        '<header class="job-head">' +
          '<div class="job-badges">' +
            '<span class="badge badge-platform">' + esc(platformLabel(d)) + '</span>' +
            '<span class="badge badge-method">' + esc(methodLabel(d)) + '</span>' +
            '<span class="pill st-' + esc(d.status) + '">' + esc(STATUS_LABEL[d.status] || d.status) + '</span>' +
          '</div>' +
          '<h1 class="job-title">' + esc(d.store_name || d.domain || 'Scrape job') + '</h1>' +
          '<a class="job-url" href="' + safeHref(d.url) + '" target="_blank" rel="noopener noreferrer">' + esc(d.url || '') + ' ' + icon('external', 14) + '</a>' +
        '</header>' +
        '<div id="job-status-slot">' + statusSlot + '</div>' +
        '<section class="products-card card" aria-label="Collected products">' +
          '<div class="products-head"><div><h2>Products</h2><p id="products-count">' + esc(productsCountText()) + '</p></div></div>' +
          '<div class="toolbar">' + toolbarHtml() + '</div>' +
          '<div class="products-area" id="products-area">' + (job.products.initialized ? '' : productsSkeleton()) + '</div>' +
          '<div class="pager" id="products-pager"></div>' +
        '</section>' +
      '</section>';

    bindToolbar();
    if (active) patchJobLive();
    if (job.products.initialized) { paintProductsArea(); paintPager(); }
  }

  function livePanelHtml() {
    return '<div class="card live-card" id="live-panel">' +
      '<div class="live-head"><span class="pulse-dot" aria-hidden="true"></span><span class="live-msg" id="live-msg" role="status">Working…</span>' + icon('sliders', 18, 'live-spinner') + '</div>' +
      '<div class="progress" id="live-progress" role="progressbar" aria-label="Job progress"><div class="progress-bar" id="live-bar"></div></div>' +
      '<dl class="live-metrics">' +
        '<div><dt>Phase</dt><dd id="live-phase">—</dd></div>' +
        '<div><dt>Processed</dt><dd id="live-processed">0</dd></div>' +
        '<div><dt>Products found</dt><dd id="live-found">0</dd></div>' +
        '<div><dt>Elapsed</dt><dd id="live-elapsed">0s</dd></div>' +
      '</dl>' +
      '<div class="log" id="log-terminal" role="log" aria-label="Job log"></div>' +
    '</div>';
  }

  function patchJobLive() {
    const job = state.job;
    if (!job || !job.data) return;
    const d = job.data;
    const p = d.progress || {};
    const msgEl = $('live-msg');
    if (!msgEl) return;
    msgEl.textContent = p.message || (d.status === 'queued' ? 'Queued — waiting for a free worker…' : 'Working…');
    const phase = p.phase || d.status || 'running';
    setText('live-phase', PHASE_LABEL[phase] || phase);
    const processed = Number(p.processed || 0);
    const total = (p.total == null) ? null : Number(p.total);
    const found = Number(p.found || 0);
    setText('live-processed', total != null ? fmtInt(processed) + ' / ' + fmtInt(total) : fmtInt(processed));
    setText('live-found', fmtInt(found));
    setText('live-elapsed', fmtElapsed(elapsedSeconds(d)));

    const progressEl = $('live-progress');
    const bar = $('live-bar');
    if (progressEl && bar) {
      let pct = (typeof p.percent === 'number') ? p.percent : null;
      if (pct == null && total != null && total > 0) pct = Math.max(0, Math.min(99, (processed / total) * 100));
      const indeterminate = (pct == null) || phase === 'queued' || d.status === 'queued';
      if (indeterminate) {
        progressEl.classList.add('indeterminate');
        progressEl.removeAttribute('aria-valuenow');
      } else {
        progressEl.classList.remove('indeterminate');
        bar.style.width = pct.toFixed(1) + '%';
        progressEl.setAttribute('aria-valuenow', String(Math.round(pct)));
        progressEl.setAttribute('aria-valuemin', '0');
        progressEl.setAttribute('aria-valuemax', '100');
      }
    }
    renderLogs();
  }

  function logLineHtml(l) {
    const dt = parseDate(l.ts);
    const time = dt ? dt.toLocaleTimeString([], { hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit' }) : '';
    const lv = ['info', 'warn', 'error', 'success', 'debug'].includes(l.level) ? l.level : 'info';
    return '<div class="log-line lv-' + lv + '"><span class="log-time">' + esc(time) + '</span><span class="log-lv">' + esc(lv === 'success' ? 'done' : lv) + '</span><span class="log-msg">' + esc(l.message) + '</span></div>';
  }

  function renderLogs() {
    const el = $('log-terminal');
    if (!el || !state.job) return;
    const logs = state.job.logs || [];
    const nearBottom = (el.scrollHeight - el.scrollTop - el.clientHeight) < 80;
    if (!logs.length) {
      if (!el.dataset.rendered) { el.innerHTML = '<div class="log-empty">Waiting for log output…</div>'; el.dataset.rendered = '1'; }
      return;
    }
    el.innerHTML = logs.map(logLineHtml).join('');
    el.dataset.rendered = '1';
    if (nearBottom) el.scrollTop = el.scrollHeight;
  }

  function errorHints(message) {
    const m = String(message || '').toLowerCase();
    const hints = [];
    if (/robots/.test(m)) hints.push('The site\'s robots.txt disallows this path. Respect it — only disable “Respect robots.txt” if you own the store or have written permission.');
    if (/429|rate.?limit/.test(m)) hints.push('The store is rate-limiting requests. Wait a few minutes and raise the crawl delay before running the job again.');
    if (/403|blocked|bot protection|captcha/.test(m)) hints.push('A bot challenge or firewall refused the request. Try a larger crawl delay, or run it from a different network.');
    if (/timed out|timeout|could not reach|network|connection/.test(m)) hints.push('Check your internet connection and that the store is online, then run the job again.');
    if (/sitemap|no product|discover|recognis|recogniz/.test(m)) hints.push('Product URLs could not be discovered. Try forcing another platform mode, or enter a specific store URL.');
    if (/non-json|unexpected response|json/.test(m)) hints.push('The catalog endpoint returned something unexpected. The plugin may be disabled or protected — try again, or use Generic HTML mode.');
    if (!hints.length) hints.push('The store may have been temporarily unavailable. Run the job again in a moment.');
    return hints.slice(0, 3);
  }

  function errorBannerHtml(d) {
    const hints = errorHints(d.error).map((h) => '<li>' + esc(h) + '</li>').join('');
    const n = Number(d.product_count || 0);
    const kept = n > 0
      ? '<p class="banner-kept">' + fmtInt(n) + ' product' + (n === 1 ? ' was' : 's were') + ' collected before the error and ' + (n === 1 ? 'is' : 'are') + ' kept below — you can still export ' + (n === 1 ? 'it' : 'them') + '.</p>'
      : '';
    return '<div class="banner banner-error" role="alert"><span class="banner-icon">' + icon('alert', 18) + '</span><div class="banner-body"><h3>Scrape failed</h3><p>' + esc(d.error || 'The job stopped with an unknown error.') + '</p>' + kept + '<ul class="hint-list">' + hints + '</ul></div></div>';
  }

  function terminalStatusHtml(d) {
    const parts = [];
    const n = Number(d.product_count || (d.stats && d.stats.products) || 0);
    if (d.status === 'failed') {
      parts.push(errorBannerHtml(d));
    } else if (d.status === 'cancelled') {
      const timedOut = /time limit/i.test((d.progress && d.progress.message) || '');
      if (timedOut) {
        parts.push('<div class="banner banner-warn" role="status"><span class="banner-icon">' + icon('alert', 18) + '</span><div class="banner-body"><h3>Time limit reached</h3><p>' + (n ? 'The scrape stopped when it reached the server time limit. The ' + fmtInt(n) + ' product' + (n === 1 ? '' : 's') + ' collected before that are kept below and can still be exported.' : 'The scrape reached the server time limit before any products were collected. Try a smaller catalog or raise the sync budget where it is safe to do so.') + '</p></div></div>');
      } else {
        parts.push('<div class="banner banner-info" role="status"><span class="banner-icon">' + icon('info', 18) + '</span><div class="banner-body"><h3>Job cancelled</h3><p>' + (n ? 'You stopped this scrape. The ' + fmtInt(n) + ' product' + (n === 1 ? '' : 's') + ' collected before cancelling are kept below and can still be exported.' : 'You stopped this scrape before any products were collected.') + '</p></div></div>');
      }
    } else if (d.status === 'completed' && d.stats && d.stats.partial_reason) {
      parts.push('<div class="banner banner-warn" role="status"><span class="banner-icon">' + icon('alert', 18) + '</span><div class="banner-body"><h3>Partial catalog</h3><p>' + esc(d.stats.partial_reason) + (n ? ' The ' + fmtInt(n) + ' product' + (n === 1 ? '' : 's') + ' collected so far ' + (n === 1 ? 'is' : 'are') + ' kept below and can be exported.' : '') + '</p></div></div>');
    } else if (d.status === 'completed' && Number((d.stats && d.stats.products) || 0) === 0) {
      parts.push('<div class="banner banner-warn" role="status"><span class="banner-icon">' + icon('alert', 18) + '</span><div class="banner-body"><h3>No products were found</h3><p>The store responded, but Cartograph could not recognise any product data. The catalog may be empty, hidden behind a filter, or rendered in a way the scraper can\'t read. Try forcing another platform mode, or check the Field guide for tips.</p></div></div>');
    }
    parts.push(statsHtml(d));
    return parts.join('');
  }

  function statsHtml(d) {
    const s = d.stats || {};
    const cur = s.currency || d.currency || '';
    const dur = s.duration_seconds != null ? fmtElapsed(s.duration_seconds) : null;
    const statusLine = d.status === 'completed' ? (s.partial_reason ? 'Completed — partial catalog' : 'Completed') : d.status === 'cancelled' ? 'Stopped early' : d.status === 'failed' ? 'Stopped with an error' : (STATUS_LABEL[d.status] || d.status);
    const metaBits = [];
    if (dur) metaBits.push('in ' + dur);
    if (cur) metaBits.push('prices in ' + cur);
    if (d.finished_at) metaBits.push(fmtDate(d.finished_at));
    const priceRange = s.min_price != null
      ? fmtMoney(s.min_price, cur) + ' – ' + fmtMoney(s.max_price, cur)
      : 'no prices found';
    const tiles = [
      { label: 'Products', ic: 'package', value: fmtInt(s.products || 0), sub: s.with_variants ? fmtInt(s.with_variants) + ' with variants' : 'items collected' },
      { label: 'Variants', ic: 'layers', value: fmtInt(s.variants || 0), sub: 'buyable options' },
      { label: 'Avg. price', ic: 'tag', value: s.avg_price != null ? fmtMoney(s.avg_price, cur) : '—', sub: priceRange },
      { label: 'On sale', ic: 'zap', value: fmtInt(s.on_sale || 0), sub: 'discounted products' },
      { label: 'Out of stock', ic: 'alert', value: fmtInt(s.out_of_stock || 0), sub: s.unknown_stock ? fmtInt(s.unknown_stock) + ' stock unknown' : 'currently unavailable' },
      { label: 'Images', ic: 'image', value: fmtInt(s.images || 0), sub: 'linked product images' },
      { label: 'Duration', ic: 'clock', value: dur || '—', sub: fmtInt(s.in_stock || 0) + ' in stock' },
    ];
    return '<div class="run-caption"><strong>' + esc(statusLine) + '</strong>' + (metaBits.length ? '<span>·</span><span>' + esc(metaBits.join(' · ')) + '</span>' : '') + '</div>' +
      '<div class="stat-grid">' + tiles.map((t) =>
        '<div class="stat-tile"><div class="stat-label">' + icon(t.ic, 14) + ' ' + esc(t.label) + '</div><div class="stat-value">' + esc(t.value) + '</div><div class="stat-sub">' + esc(t.sub) + '</div></div>'
      ).join('') + '</div>';
  }

  /* ======================================================================
     Products list, filters and pagination
     ====================================================================== */

  function productsSkeleton() {
    let rows = '';
    for (let i = 0; i < 5; i++) {
      rows += '<div class="sk-product" aria-hidden="true"><span class="skeleton thumb"></span><span class="skeleton" style="flex:1;height:14px;max-width:340px"></span><span class="skeleton" style="width:88px;height:14px"></span><span class="skeleton" style="width:74px;height:20px;border-radius:999px"></span></div>';
    }
    return '<div class="products-loading">' + rows + '</div>';
  }

  function productsCountText() {
    const job = state.job;
    if (!job || !job.data) return '';
    const p = job.products;
    const d = job.data;
    const totalAll = Number(d.product_count || 0);
    if (p.initialized) {
      const label = fmtInt(p.total) + ' matching' + (p.total === 1 ? ' product' : ' products');
      if (p.total === totalAll) return fmtInt(p.total) + ' product' + (p.total === 1 ? '' : 's') + ' collected';
      return label + ' · ' + fmtInt(totalAll) + ' collected';
    }
    if (isActive(d.status)) return 'Collecting products…';
    return fmtInt(totalAll) + ' product' + (totalAll === 1 ? '' : 's') + ' collected';
  }

  function toolbarHtml() {
    const p = state.job.products;
    const cats = p.categories || [];
    const hasCurrent = cats.some((c) => c.name === p.category);
    let catOpts = '<option value="">All categories</option>' + cats.map((c) =>
      '<option value="' + esc(c.name) + '"' + (c.name === p.category ? ' selected' : '') + '>' + esc(c.name) + ' (' + fmtInt(c.count) + ')</option>'
    ).join('');
    if (p.category && !hasCurrent) catOpts += '<option value="' + esc(p.category) + '" selected>' + esc(p.category) + '</option>';
    const stockOpts = [['all', 'All stock'], ['in', 'In stock'], ['out', 'Out of stock'], ['unknown', 'Stock unknown']].map(([v, l]) =>
      '<option value="' + v + '"' + (p.stock === v ? ' selected' : '') + '>' + l + '</option>'
    ).join('');
    const sortOpts = [['position', 'Catalog order'], ['price_asc', 'Price: low to high'], ['price_desc', 'Price: high to low'], ['title_asc', 'Title: A–Z'], ['title_desc', 'Title: Z–A']].map(([v, l]) =>
      '<option value="' + v + '"' + (p.sort === v ? ' selected' : '') + '>' + l + '</option>'
    ).join('');
    return '<div class="search-box">' + icon('search', 16) +
        '<input id="f-search" type="search" placeholder="Search title, SKU, vendor, category…" value="' + esc(p.q) + '" autocomplete="off" spellcheck="false" aria-label="Search products">' +
      '</div>' +
      '<select id="f-category" class="select select-cat" aria-label="Filter by category">' + catOpts + '</select>' +
      '<select id="f-stock" class="select select-stock" aria-label="Filter by stock">' + stockOpts + '</select>' +
      '<select id="f-sort" class="select select-sort" aria-label="Sort products">' + sortOpts + '</select>';
  }

  function bindToolbar() {
    if (!state.job) return;
    const p = state.job.products;
    const search = $('f-search');
    if (search) {
      search.addEventListener('input', () => {
        clearTimeout(p.searchTimer);
        p.searchTimer = setTimeout(() => {
          if (!state.job || state.job.products !== p) return;
          p.q = search.value.trim();
          p.page = 1;
          loadProducts(false);
        }, 300);
      });
    }
    const cat = $('f-category');
    if (cat) cat.addEventListener('change', () => { p.category = cat.value; p.page = 1; loadProducts(false); });
    const stock = $('f-stock');
    if (stock) stock.addEventListener('change', () => { p.stock = stock.value; p.page = 1; loadProducts(false); });
    const sort = $('f-sort');
    if (sort) sort.addEventListener('change', () => { p.sort = sort.value; p.page = 1; loadProducts(false); });
  }

  function syncCategorySelect() {
    const cat = $('f-category');
    if (!cat || !state.job) return;
    const p = state.job.products;
    const cats = p.categories || [];
    const names = new Set(cats.map((c) => c.name));
    let opts = '<option value="">All categories</option>' + cats.map((c) =>
      '<option value="' + esc(c.name) + '">' + esc(c.name) + ' (' + fmtInt(c.count) + ')</option>'
    ).join('');
    if (p.category && !names.has(p.category)) opts += '<option value="' + esc(p.category) + '">' + esc(p.category) + '</option>';
    cat.innerHTML = opts;
    cat.value = p.category || '';
  }

  async function loadProducts(initial) {
    const job = state.job;
    if (!job || !job.data) return;
    const p = job.products;
    const seq = ++job.productFetchSeq;
    p.loading = true;
    const area = $('products-area');
    if (area && p.initialized && p.items.length) area.classList.add('is-refreshing');
    const params = new URLSearchParams({
      page: String(p.page), per_page: String(p.per_page), q: p.q,
      category: p.category, stock: p.stock, sort: p.sort,
    });
    try {
      const data = await api('/api/jobs/' + encodeURIComponent(job.id) + '/products?' + params.toString());
      if (state.route.name !== 'job' || state.job !== job || seq !== job.productFetchSeq) return;
      const prevCats = JSON.stringify(p.categories);
      p.items = data.items || [];
      p.page = data.page || 1;
      p.pages = data.pages || 0;
      p.total = data.total || 0;
      p.per_page = data.per_page || p.per_page;
      p.categories = data.categories || [];
      p.loading = false;
      p.error = null;
      p.initialized = true;
      job.productsLoadedFound = foundCount(job.data);
      paintProductsArea();
      paintPager();
      setText('products-count', productsCountText());
      if (JSON.stringify(p.categories) !== prevCats) syncCategorySelect();
      else {
        // Keep the select value in sync when the server clamped the page or filters changed.
        const cat = $('f-category');
        if (cat) cat.value = p.category || '';
      }
    } catch (err) {
      if (state.route.name !== 'job' || state.job !== job || seq !== job.productFetchSeq) return;
      p.loading = false;
      p.error = err.message || 'Could not load products.';
      paintProductsArea();
    }
  }

  function productRowHtml(item) {
    const job = state.job;
    const cur = item.currency || (job.data && job.data.currency) || '';
    const priceText = fmtPriceRange(item.price, item.price_max, cur);
    const was = (item.regular_price != null && item.price != null && Number(item.regular_price) > Number(item.price))
      ? '<span class="price-was">' + esc(fmtMoney(item.regular_price, cur)) + '</span>' : '';
    const sub = [item.vendor, item.sku ? 'SKU ' + item.sku : ''].filter(Boolean).join(' · ');
    const vc = Number(item.variants_count || 0);
    const cls = stockClass(item.stock_status, item.in_stock);
    return '<div class="prow" role="button" tabindex="0" data-action="open-product" data-id="' + esc(item.id) + '" aria-label="Open details for ' + esc(item.title || 'product') + '">' +
      thumbHtml(item.image, item.title) +
      '<div class="pinfo"><div class="ptitle">' + esc(item.title || 'Untitled product') + '</div><div class="psub">' + esc(sub || '—') + '</div></div>' +
      '<div class="pcat">' + esc(item.category || '—') + '</div>' +
      '<div class="pprice"><span class="price-now">' + esc(priceText) + '</span>' + was + '</div>' +
      '<div class="pstock"><span class="pill st-' + esc(cls) + '">' + esc(stockLabel(item.stock_status, item.in_stock)) + '</span></div>' +
      '<div class="pvar">' + (vc ? fmtInt(vc) + (vc === 1 ? ' variant' : ' variants') : '—') + '</div>' +
      '<div class="parrow">' + icon('chevronRight', 18) + '</div>' +
    '</div>';
  }

  function paintProductsArea() {
    const area = $('products-area');
    const job = state.job;
    if (!area || !job || !job.data) return;
    const p = job.products;
    const d = job.data;
    area.classList.remove('is-refreshing');
    if (p.error) {
      area.innerHTML = '<div class="empty"><div class="empty-icon">' + icon('alert', 24) + '</div><h3>Couldn\'t load products</h3><p>' + esc(p.error) + '</p><button type="button" class="btn btn-secondary" data-action="reload-products">' + icon('refresh', 16) + ' Try again</button></div>';
      return;
    }
    if (!p.initialized) {
      area.innerHTML = productsSkeleton();
      return;
    }
    if (!p.items.length) {
      const filtering = !!(p.q || p.category || p.stock !== 'all' || p.sort !== 'position');
      const active = isActive(d.status);
      if (filtering) {
        area.innerHTML = '<div class="empty"><div class="empty-icon">' + icon('search', 24) + '</div><h3>No products match these filters</h3><p>Try a different search term, or reset the category and stock filters.</p><button type="button" class="btn btn-secondary" data-action="reset-filters">' + icon('refresh', 16) + ' Reset filters</button></div>';
      } else if (active) {
        area.innerHTML = '<div class="empty"><span class="spinner spinner-lg"></span><h3>Waiting for the first products…</h3><p>The scraper is still reading the catalog. Results will appear here as they arrive.</p></div>';
      } else {
        area.innerHTML = '<div class="empty"><div class="empty-icon">' + icon('package', 24) + '</div><h3>No products collected</h3><p>This job finished without collecting any products. Check the job log above to see what happened.</p></div>';
      }
      return;
    }
    area.innerHTML =
      '<div class="prow prow-head" aria-hidden="true"><span></span><span>Product</span><span class="pcat">Category</span><span>Price</span><span>Stock</span><span class="pvar">Variants</span><span></span></div>' +
      p.items.map(productRowHtml).join('');
  }

  function paintPager() {
    const el = $('products-pager');
    const job = state.job;
    if (!el || !job) return;
    const p = job.products;
    if (!p.initialized || p.pages <= 1) { el.innerHTML = ''; return; }
    const from = (p.page - 1) * p.per_page + 1;
    const to = Math.min(p.total, p.page * p.per_page);
    el.innerHTML = '<span class="pager-info">Showing ' + fmtInt(from) + '–' + fmtInt(to) + ' of ' + fmtInt(p.total) + ' · Page ' + fmtInt(p.page) + ' of ' + fmtInt(p.pages) + '</span>' +
      '<span class="pager-btns"><button type="button" class="btn btn-secondary btn-sm" data-action="page-prev"' + (p.page <= 1 ? ' disabled' : '') + '>' + icon('arrowLeft', 15) + ' Prev</button>' +
      '<button type="button" class="btn btn-secondary btn-sm" data-action="page-next"' + (p.page >= p.pages ? ' disabled' : '') + '>Next ' + icon('arrowRight', 15) + '</button></span>';
  }

  /* ======================================================================
     Job actions: cancel, rerun, delete, export
     ====================================================================== */

  function syncExportButtons() {
    const job = state.job;
    if (!job || !job.data) return;
    const canExport = Number(job.data.product_count || 0) > 0;
    document.querySelectorAll('#app [data-action="export"]').forEach((b) => {
      const fmt = b.dataset.format;
      const busy = job.exporting === fmt;
      b.disabled = !canExport || !!job.exporting;
      b.innerHTML = (busy ? '<span class="spinner"></span>' : '') + (fmt === 'xlsx' ? 'Excel' : String(fmt || '').toUpperCase());
    });
  }

  async function exportCurrentJob(format, btn) {
    const job = state.job;
    if (!job || job.exporting) return;
    job.exporting = format;
    syncExportButtons();
    try {
      const res = await fetch('/api/jobs/' + encodeURIComponent(job.id) + '/export?format=' + encodeURIComponent(format));
      if (!res.ok) {
        let message = 'Export failed (HTTP ' + res.status + ').';
        try {
          const data = await res.json();
          if (data && data.error) message = data.error;
        } catch (e) { /* not JSON */ }
        throw new Error(message);
      }
      const blob = await res.blob();
      let filename = 'cartograph-' + String(job.id).slice(0, 8) + '.' + format;
      const cd = res.headers.get('Content-Disposition') || '';
      const m = /filename="?([^";]+)"?/i.exec(cd);
      if (m && m[1]) filename = m[1];
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      a.rel = 'noopener';
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
      toast((format === 'xlsx' ? 'Excel workbook' : format.toUpperCase() + ' file') + ' downloaded.', 'success');
    } catch (err) {
      toast(err.message || 'Export failed.', 'error');
    } finally {
      if (state.job === job) {
        job.exporting = null;
        if (state.route.name === 'job' && state.job.data) syncExportButtons();
      }
    }
  }

  async function cancelCurrentJob() {
    const job = state.job;
    if (!job || !job.data) return;
    try {
      const data = await api('/api/jobs/' + encodeURIComponent(job.id) + '/cancel', { method: 'POST' });
      if (state.route.name !== 'job' || state.job !== job) return;
      const logs = data.logs || job.logs;
      delete data.logs;
      job.data = data;
      job.logs = logs;
      renderJobView();
      loadProducts(false);
      refreshOverview();
      schedulePoll(600);
    } catch (err) {
      toast(err.message || 'Could not cancel the job.', 'error');
      if (state.job === job) refreshJob(false);
    }
  }

  async function rerunCurrentJob(btn) {
    const job = state.job;
    if (!job) return;
    if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner"></span> ' + (inlineMode() ? 'Scraping…' : 'Starting…'); }
    try {
      const created = await api('/api/jobs/' + encodeURIComponent(job.id) + '/rerun', { method: 'POST' });
      announceJobStart(created, 'New scrape started.');
      location.hash = '#/jobs/' + created.id;
    } catch (err) {
      toast(err.message || 'Could not restart the job.', 'error');
      if (btn) { btn.disabled = false; btn.innerHTML = icon('refresh', 16) + ' Run again'; }
    }
  }

  async function deleteCurrentJob(btn) {
    const job = state.job;
    if (!job || !job.data) return;
    const n = Number(job.data.product_count || 0);
    const ok = window.confirm('Delete this job' + (n ? ' and its ' + fmtInt(n) + ' collected product' + (n === 1 ? '' : 's') : '') + '? This cannot be undone.');
    if (!ok) return;
    if (btn) btn.disabled = true;
    try {
      await api('/api/jobs/' + encodeURIComponent(job.id), { method: 'DELETE' });
      toast('Job deleted.', 'success');
      refreshOverview();
      location.hash = '#/history';
    } catch (err) {
      toast(err.message || 'Could not delete the job.', 'error');
      if (btn) btn.disabled = false;
    }
  }

  /* ======================================================================
     Delegated events inside the main view
     ====================================================================== */

  function onAppClick(event) {
    const target = event.target.closest ? event.target.closest('[data-action]') : null;
    if (!target) return;
    const app = $('app');
    if (!app || !app.contains(target)) return;
    const action = target.dataset.action;

    if (action === 'open-product') { openDrawer(target.dataset.id); return; }
    if (action === 'page-prev' || action === 'page-next') {
      const job = state.job;
      if (!job) return;
      const p = job.products;
      const next = action === 'page-next' ? Math.min(p.pages, p.page + 1) : Math.max(1, p.page - 1);
      if (next !== p.page) {
        p.page = next;
        loadProducts(false);
        const card = document.querySelector('.products-card');
        if (card && card.scrollIntoView) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
      }
      return;
    }
    if (action === 'reset-filters') {
      const job = state.job;
      if (!job) return;
      const p = job.products;
      p.q = ''; p.category = ''; p.stock = 'all'; p.sort = 'position'; p.page = 1;
      const s = $('f-search'); if (s) s.value = '';
      const c = $('f-category'); if (c) c.value = '';
      const st = $('f-stock'); if (st) st.value = 'all';
      const so = $('f-sort'); if (so) so.value = 'position';
      loadProducts(false);
      return;
    }
    if (action === 'reload-products') { loadProducts(false); return; }
    if (action === 'retry-job') {
      const job = state.job;
      if (!job) return;
      const id = job.id;
      state.job = freshJobState(id);
      renderJobShell();
      refreshJob(true);
      return;
    }
    if (action === 'cancel-job') { cancelCurrentJob(); return; }
    if (action === 'rerun-job') { rerunCurrentJob(target); return; }
    if (action === 'delete-job') { deleteCurrentJob(target); return; }
    if (action === 'export') { exportCurrentJob(target.dataset.format, target); return; }
    if (action === 'history-filter') { historyState.filter = target.dataset.filter || 'all'; paintHistory(); return; }
    if (action === 'reload-history') { loadHistory(); return; }
    if (action === 'delete-history') { deleteHistoryJob(target.dataset.id, target); return; }
  }

  function onAppKeydown(event) {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    const row = event.target && event.target.closest ? event.target.closest('.prow[data-action="open-product"]') : null;
    if (row && event.target === row) {
      event.preventDefault();
      openDrawer(row.dataset.id);
    }
  }

  /* ======================================================================
     Product drawer
     ====================================================================== */

  function openDrawer(productId) {
    const job = state.job;
    if (!job || !job.id || !productId) return;
    const prevSeq = state.drawer ? state.drawer.seq : 0;
    state.drawer = {
      open: true, productId: productId, product: null, loading: true, error: null,
      tab: 'overview', imageIndex: 0, seq: prevSeq + 1, lastFocus: document.activeElement,
    };
    document.body.style.overflow = 'hidden';
    renderDrawer();
    const closeBtn = document.querySelector('#drawer-root .drawer-head .icon-btn');
    if (closeBtn) closeBtn.focus();
    loadDrawerProduct();
  }

  function closeDrawer(opts) {
    const restore = !(opts && opts.restoreFocus === false);
    const dr = state.drawer;
    const wasOpen = !!(dr && dr.open);
    const lastFocus = dr && dr.lastFocus;
    const root = $('drawer-root');
    if (root) root.innerHTML = '';
    state.drawer = {
      open: false, productId: null, product: null, loading: false, error: null,
      tab: 'overview', imageIndex: 0, seq: (dr ? dr.seq : 0) + 1, lastFocus: null,
    };
    document.body.style.overflow = '';
    if (wasOpen && restore && lastFocus && document.contains(lastFocus) && typeof lastFocus.focus === 'function') {
      try { lastFocus.focus(); } catch (e) { /* element may be gone */ }
    }
  }

  async function loadDrawerProduct() {
    const job = state.job;
    const dr = state.drawer;
    if (!job || !dr.open) return;
    const seq = dr.seq;
    const jobId = job.id;
    const pid = dr.productId;
    try {
      const product = await api('/api/jobs/' + encodeURIComponent(jobId) + '/products/' + encodeURIComponent(pid));
      if (!state.drawer.open || state.drawer.seq !== seq || !state.job || state.job.id !== jobId) return;
      dr.product = product;
      dr.loading = false;
      dr.error = null;
      renderDrawer();
    } catch (err) {
      if (!state.drawer.open || state.drawer.seq !== seq) return;
      dr.loading = false;
      dr.error = err.message || 'Could not load this product.';
      renderDrawer();
    }
  }

  function drawerSkeletonHtml() {
    return '<div class="drawer-loading"><div class="skeleton" style="width:100%;aspect-ratio:16/10;border-radius:16px" aria-hidden="true"></div><div class="skeleton" style="width:72%;height:26px" aria-hidden="true"></div><div class="skeleton" style="width:46%;height:14px" aria-hidden="true"></div><div class="skeleton" style="width:100%;height:12px" aria-hidden="true"></div><div class="skeleton" style="width:92%;height:12px" aria-hidden="true"></div><div class="skeleton" style="width:78%;height:12px" aria-hidden="true"></div><p class="muted small" role="status">Loading product details…</p></div>';
  }

  function renderDrawer() {
    const root = $('drawer-root');
    if (!root) return;
    const dr = state.drawer;
    if (!dr.open) { root.innerHTML = ''; return; }
    let body;
    if (dr.loading) {
      body = drawerSkeletonHtml();
    } else if (dr.error) {
      body = '<div class="empty"><div class="empty-icon">' + icon('alert', 24) + '</div><h3>Couldn\'t load this product</h3><p>' + esc(dr.error) + '</p><button type="button" class="btn btn-secondary" data-drawer-action="retry">' + icon('refresh', 16) + ' Try again</button></div>';
    } else if (dr.product) {
      body = drawerProductHtml(dr.product);
    } else {
      body = '';
    }
    root.innerHTML =
      '<div class="drawer-overlay" data-drawer-action="close"></div>' +
      '<aside class="drawer" role="dialog" aria-modal="true" aria-label="Product details">' +
        '<header class="drawer-head"><span class="eyebrow small">' + icon('package', 14) + ' Product details</span><button type="button" class="icon-btn" data-drawer-action="close" aria-label="Close product details">' + icon('x', 18) + '</button></header>' +
        '<div class="drawer-body" id="drawer-body">' + body + '</div>' +
      '</aside>';
  }

  function tabBtnHtml(key, label, current) {
    const on = key === current;
    return '<button type="button" class="tab' + (on ? ' is-active' : '') + '" role="tab" id="tabbtn-' + key + '" aria-selected="' + (on ? 'true' : 'false') + '" aria-controls="tab-' + key + '" data-drawer-action="tab" data-tab="' + key + '">' + esc(label) + '</button>';
  }

  function drawerProductHtml(p) {
    const dr = state.drawer;
    const cur = p.currency || '';
    let images = (Array.isArray(p.images) ? p.images : []).filter((im) => im && rawImgUrl(im.src));
    if (!images.length && rawImgUrl(p.featured_image)) images = [{ src: p.featured_image, alt: p.title || '' }];
    const idx = Math.max(0, Math.min(dr.imageIndex || 0, Math.max(0, images.length - 1)));
    const mainImg = images[idx];

    const gallery = mainImg
      ? '<div class="gallery-main"><img id="gallery-main-img" src="' + esc(rawImgUrl(mainImg.src)) + '" alt="' + esc(mainImg.alt || p.title || 'Product image') + '" referrerpolicy="no-referrer" decoding="async"></div>'
      : '<div class="gallery-main"><div class="gallery-empty">' + icon('image', 30) + '<span>No product image available</span></div></div>';
    const thumbs = images.length > 1
      ? '<div class="gallery-thumbs" role="group" aria-label="Product images">' + images.map((im, i) =>
          '<button type="button" class="gthumb' + (i === idx ? ' is-active' : '') + '" data-drawer-action="image" data-index="' + i + '" aria-label="Show image ' + (i + 1) + ' of ' + images.length + '" aria-pressed="' + (i === idx ? 'true' : 'false') + '"><img src="' + esc(rawImgUrl(im.src)) + '" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer"></button>'
        ).join('') + '</div>'
      : '';

    const isRange = p.price_max != null && p.price != null && Number(p.price_max) > Number(p.price);
    const priceText = fmtPriceRange(p.price, p.price_max, cur);
    let compare = '';
    if (!isRange && p.regular_price != null && p.price != null && Number(p.regular_price) > Number(p.price)) {
      compare = '<span class="price-was">' + esc(fmtMoney(p.regular_price, cur)) + '</span>';
    }
    if (!isRange && p.price != null && Number(p.price) === 0) compare += '<span class="save-pill">Free</span>';
    let save = '';
    if (p.regular_price != null && p.price != null && Number(p.regular_price) > Number(p.price) && Number(p.price) > 0) {
      const pct = Math.round((1 - Number(p.price) / Number(p.regular_price)) * 100);
      if (pct >= 1 && pct < 100) save = '<span class="save-pill">Save ' + pct + '%</span>';
    }
    const stockCls = stockClass(p.stock_status, p.in_stock);

    const subBits = [];
    if (p.vendor || p.brand) subBits.push(p.vendor || p.brand);
    if (p.sku) subBits.push('SKU ' + p.sku);
    const sub = subBits.join(' · ');

    const cats = (Array.isArray(p.categories) ? p.categories : []).map((c) => '<span class="chip-cat">' + icon('tag', 12) + esc(c) + '</span>').join('');
    const tags = (Array.isArray(p.tags) ? p.tags : []).map((t) => '<span class="chip-tag">#' + esc(t) + '</span>').join('');
    const chips = (cats || tags) ? '<div class="chip-row">' + cats + tags + '</div>' : '';

    const link = rawHttpUrl(p.product_url)
      ? '<div class="drawer-link"><a class="btn btn-secondary" href="' + safeHref(p.product_url) + '" target="_blank" rel="noopener noreferrer">' + icon('external', 16) + ' View on store</a></div>'
      : '';

    const variants = Array.isArray(p.variants) ? p.variants : [];
    const tab = ['overview', 'variants', 'json'].includes(dr.tab) ? dr.tab : 'overview';

    // ---- Overview panel
    const descText = p.description || '';
    const shortText = p.short_description || '';
    const detailItems = [];
    const addDetail = (label, value) => {
      if (value != null && value !== '' && value !== '—') detailItems.push([label, String(value)]);
    };
    addDetail('Product ID', p.id);
    addDetail('SKU', p.sku);
    addDetail('GTIN', p.gtin);
    addDetail('Type', p.product_type);
    addDetail('Brand', p.brand || p.vendor);
    if (p.rating != null) {
      let ratingText = String(p.rating) + ' / 5';
      if (p.review_count != null) ratingText += ' · ' + fmtInt(p.review_count) + ' review' + (Number(p.review_count) === 1 ? '' : 's');
      addDetail('Rating', ratingText);
    }
    if (p.weight != null) addDetail('Weight', String(p.weight) + (p.weight_unit ? ' ' + p.weight_unit : ''));
    if (p.dimensions && typeof p.dimensions === 'object') {
      const parts = ['length', 'width', 'height'].map((k) => (p.dimensions[k] != null && p.dimensions[k] !== '') ? String(p.dimensions[k]) : '?');
      if (parts.some((x) => x !== '?')) addDetail('Dimensions', parts.join(' × '));
    }
    addDetail('Created', fmtDate(p.created_at, false));
    addDetail('Updated', fmtDate(p.updated_at, false));
    const srcLabel = [PLATFORM_LABEL[p.platform] || p.platform || '', METHOD_LABEL[p.source && p.source.method] || ''].filter(Boolean).join(' · ');
    addDetail('Collected via', srcLabel);
    const detailHtml = detailItems.length
      ? '<div class="detail-grid">' + detailItems.map(([k, v]) => '<div class="detail-item"><dt>' + esc(k) + '</dt><dd>' + esc(v) + '</dd></div>').join('') + '</div>'
      : '';

    const attrs = (Array.isArray(p.attributes) ? p.attributes : []).filter((a) => a && a.name && Array.isArray(a.values) && a.values.length);
    const attrHtml = attrs.length
      ? '<h3 class="sub-heading">Attributes</h3><div class="table-scroll"><table class="attr-table"><tbody>' + attrs.map((a) =>
          '<tr><th scope="row">' + esc(a.name) + '</th><td>' + esc(a.values.join(', ')) + '</td></tr>'
        ).join('') + '</tbody></table></div>'
      : '';

    const overviewPanel =
      '<div class="tab-panel' + (tab === 'overview' ? ' is-active' : '') + '" id="tab-overview" role="tabpanel" aria-labelledby="tabbtn-overview">' +
        (shortText ? '<div class="desc-block"><div class="desc-label">In short</div><div class="desc-text short-desc">' + esc(shortText) + '</div></div>' : '') +
        '<div class="desc-block"><div class="desc-label">Description</div>' + (descText
          ? '<div class="desc-text">' + esc(descText) + '</div>'
          : '<p class="muted small">The store did not provide a description for this product.</p>') + '</div>' +
        detailHtml + attrHtml +
      '</div>';

    // ---- Variants panel
    let variantRows;
    if (variants.length) {
      variantRows = variants.map((v) => {
        const vp = v.price != null ? fmtMoney(v.price, cur) : '—';
        const vwas = (v.regular_price != null && v.price != null && Number(v.regular_price) > Number(v.price))
          ? '<div class="price-was">' + esc(fmtMoney(v.regular_price, cur)) + '</div>' : '';
        const vc = stockClass(v.stock_status, v.in_stock);
        const opts = (v.options && typeof v.options === 'object')
          ? Object.keys(v.options).map((k) => k + ': ' + v.options[k]).join(' · ') : '';
        return '<tr><td class="vt-title">' + esc(v.title || 'Default') + '</td><td class="vt-mono">' + esc(v.sku || '—') + '</td><td class="vt-num">' + esc(vp) + vwas + '</td><td><span class="pill st-' + esc(vc) + '">' + esc(stockLabel(v.stock_status, v.in_stock)) + '</span></td><td class="vt-options">' + esc(opts || '—') + '</td></tr>';
      }).join('');
    } else {
      variantRows = '<tr><td class="vt-title">Default</td><td class="vt-mono">' + esc(p.sku || '—') + '</td><td class="vt-num">' + esc(priceText) + '</td><td><span class="pill st-' + esc(stockCls) + '">' + esc(stockLabel(p.stock_status, p.in_stock)) + '</span></td><td class="vt-options">—</td></tr>';
    }
    const variantsPanel =
      '<div class="tab-panel' + (tab === 'variants' ? ' is-active' : '') + '" id="tab-variants" role="tabpanel" aria-labelledby="tabbtn-variants">' +
        '<div class="table-scroll"><table class="vtable"><thead><tr><th>Variant</th><th>SKU</th><th>Price</th><th>Stock</th><th>Options</th></tr></thead><tbody>' + variantRows + '</tbody></table></div>' +
        (variants.length > 1 ? '<p class="muted small" style="margin-top:10px">Prices and stock are shown per variant as published by the store.</p>' : '<p class="muted small" style="margin-top:10px">No variant breakdown was published for this product.</p>') +
      '</div>';

    // ---- JSON panel
    const jsonPanel =
      '<div class="tab-panel' + (tab === 'json' ? ' is-active' : '') + '" id="tab-json" role="tabpanel" aria-labelledby="tabbtn-json">' +
        '<div class="json-toolbar"><span>Normalised product record</span><button type="button" class="btn btn-secondary btn-sm" data-drawer-action="copy-json">' + icon('copy', 14) + ' Copy JSON</button></div>' +
        '<pre class="json-view" id="drawer-json" tabindex="0">' + esc(JSON.stringify(p, null, 2)) + '</pre>' +
      '</div>';

    const footer = '<div class="drawer-foot">Scraped ' + esc(fmtDate(p.scraped_at)) + (srcLabel ? ' · Source: ' + esc(srcLabel) : '') + '. Product details belong to the store and may change over time.</div>';

    return gallery + thumbs +
      '<h2 class="drawer-title">' + esc(p.title || 'Untitled product') + '</h2>' +
      (sub ? '<p class="drawer-sub">' + esc(sub) + '</p>' : '') +
      '<div class="price-row"><span class="price-big">' + esc(priceText) + '</span>' + compare + save + '<span class="pill st-' + esc(stockCls) + '">' + esc(stockLabel(p.stock_status, p.in_stock)) + '</span></div>' +
      chips + link +
      '<div class="tabs" role="tablist" aria-label="Product information">' +
        tabBtnHtml('overview', 'Overview', tab) +
        tabBtnHtml('variants', 'Variants (' + variants.length + ')', tab) +
        tabBtnHtml('json', 'JSON', tab) +
      '</div>' +
      overviewPanel + variantsPanel + jsonPanel + footer;
  }

  function paintDrawerTabs() {
    const tab = state.drawer.tab;
    document.querySelectorAll('#drawer-root .tab').forEach((b) => {
      const on = b.dataset.tab === tab;
      b.classList.toggle('is-active', on);
      b.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    document.querySelectorAll('#drawer-root .tab-panel').forEach((panel) => {
      panel.classList.toggle('is-active', panel.id === 'tab-' + tab);
    });
  }

  function paintDrawerGallery() {
    const p = state.drawer.product;
    if (!p) return;
    let images = (Array.isArray(p.images) ? p.images : []).filter((im) => im && rawImgUrl(im.src));
    if (!images.length && rawImgUrl(p.featured_image)) images = [{ src: p.featured_image, alt: p.title || '' }];
    if (!images.length) return;
    const idx = Math.max(0, Math.min(state.drawer.imageIndex || 0, images.length - 1));
    const main = document.querySelector('#drawer-root .gallery-main');
    const img = $('gallery-main-img');
    if (main && img) {
      const src = rawImgUrl(images[idx].src);
      if (src) {
        img.style.visibility = '';
        img.src = src;
        img.alt = images[idx].alt || p.title || 'Product image';
        main.classList.remove('img-broken');
      }
    }
    document.querySelectorAll('#drawer-root .gthumb').forEach((t, i) => {
      const on = i === idx;
      t.classList.toggle('is-active', on);
      t.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
  }

  async function copyDrawerJson(btn) {
    const p = state.drawer.product;
    if (!p) return;
    const text = JSON.stringify(p, null, 2);
    let ok = false;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
        ok = true;
      }
    } catch (e) { ok = false; }
    if (!ok) {
      try {
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.setAttribute('readonly', '');
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        ok = document.execCommand('copy');
        ta.remove();
      } catch (e) { ok = false; }
    }
    if (btn) {
      const old = btn.innerHTML;
      btn.innerHTML = icon(ok ? 'check' : 'alert', 14) + (ok ? ' Copied' : ' Copy failed');
      setTimeout(() => { btn.innerHTML = old; }, 1600);
    }
    toast(ok ? 'Product JSON copied to clipboard.' : 'Couldn\'t access the clipboard — select the JSON and copy it manually.', ok ? 'success' : 'warn');
  }

  function onDrawerClick(event) {
    const target = event.target.closest ? event.target.closest('[data-drawer-action]') : null;
    if (!target) return;
    const action = target.dataset.drawerAction;
    if (action === 'close') { closeDrawer(); return; }
    if (action === 'retry') {
      state.drawer.loading = true;
      state.drawer.error = null;
      renderDrawer();
      loadDrawerProduct();
      return;
    }
    if (action === 'tab') { state.drawer.tab = target.dataset.tab || 'overview'; paintDrawerTabs(); return; }
    if (action === 'image') { state.drawer.imageIndex = Number(target.dataset.index) || 0; paintDrawerGallery(); return; }
    if (action === 'copy-json') { copyDrawerJson(target); return; }
  }

  /* ======================================================================
     Field guide view
     ====================================================================== */

  function renderGuide(app) {
    const fields = [
      'id', 'title', 'handle', 'product_url', 'vendor', 'brand', 'product_type', 'sku', 'gtin',
      'price', 'price_max', 'regular_price', 'sale_price', 'currency', 'on_sale',
      'in_stock', 'stock_status', 'stock_quantity', 'total_sales',
      'variants[]', 'options[]', 'attributes[]', 'categories[]', 'tags[]',
      'rating', 'review_count', 'featured',
      'description', 'short_description', 'images[]', 'featured_image',
      'weight', 'weight_unit', 'dimensions', 'created_at', 'updated_at', 'scraped_at', 'extra{}', 'source',
    ];
    const keyFields = new Set(['variants[]', 'price', 'currency', 'in_stock', 'images[]', 'options[]']);
    const chips = fields.map((f) => '<span class="field-chip' + (keyFields.has(f) ? ' key' : '') + '">' + esc(f) + '</span>').join('');

    app.innerHTML = `
    <section class="view view-guide">
      <header class="hero">
        <p class="eyebrow"><span class="dot"></span>Field guide</p>
        <h1>How Cartograph reads <em>a storefront.</em></h1>
        <p class="lede">A practical reference for what gets collected, how each platform is handled, and what to do when a store pushes back.</p>
      </header>

      <div class="guide-grid">
        <div class="guide-main">

          <section class="guide-section card" id="fields">
            <p class="eyebrow small">01 — Data model</p>
            <h2>What gets extracted</h2>
            <p>Every engine writes into the same normalised product record. Missing values stay empty rather than being guessed, so you can tell what the store actually published.</p>
            <div class="field-cloud">${chips}</div>
            <div class="table-scroll" style="margin-top:16px">
              <table class="gtable">
                <thead><tr><th>Group</th><th>Fields</th><th>Notes</th></tr></thead>
                <tbody>
                  <tr><td>Identity</td><td><code>id</code>, <code>title</code>, <code>handle</code>, <code>product_url</code>, <code>vendor</code>, <code>brand</code>, <code>product_type</code>, <code>sku</code>, <code>gtin</code></td><td>IDs come from the platform (Shopify product ID, WooCommerce post ID) or a URL-derived slug in HTML mode.</td></tr>
                  <tr><td>Pricing</td><td><code>price</code>, <code>price_max</code>, <code>regular_price</code>, <code>sale_price</code>, <code>currency</code>, <code>on_sale</code></td><td>For variable products, <code>price</code> is the cheapest variant and <code>price_max</code> the highest.</td></tr>
                  <tr><td>Availability</td><td><code>in_stock</code>, <code>stock_status</code>, <code>stock_quantity</code>, <code>total_sales</code></td><td><code>stock_quantity</code> is only filled when the store publishes a real count; <code>in_stock</code> can be unknown.</td></tr>
                  <tr><td>Variants</td><td><code>variants[]</code>, <code>options[]</code></td><td>Each variant can carry its own SKU, GTIN, price, sale price, stock, options, weight, dimensions and image.</td></tr>
                  <tr><td>Merchandising</td><td><code>categories[]</code>, <code>tags[]</code>, <code>attributes[]</code>, <code>rating</code>, <code>review_count</code>, <code>featured</code></td><td>Attributes keep their original names, such as <code>Size</code>, <code>Colour</code> or <code>Material</code>.</td></tr>
                  <tr><td>Content &amp; media</td><td><code>description</code>, <code>short_description</code>, <code>images[]</code>, <code>featured_image</code></td><td>Descriptions are converted to plain text; image URLs are stored absolute.</td></tr>
                  <tr><td>Provenance</td><td><code>scraped_at</code>, <code>created_at</code>, <code>updated_at</code>, <code>source{platform, method}</code>, <code>extra{}</code></td><td><code>extra</code> keeps platform-specific fields like WooCommerce tax status or Shopify options.</td></tr>
                </tbody>
              </table>
            </div>
          </section>

          <section class="guide-section card" id="platforms">
            <p class="eyebrow small">02 — Engines</p>
            <h2>How each platform is read</h2>
            <p>Cartograph first fingerprints the store, then picks the richest route that robots.txt and the public endpoints allow.</p>
            <div class="steps">
              <div class="step"><span class="step-no">1</span><h4>Detect</h4><p>Reads the landing page for Shopify and WooCommerce signals, then probes the public catalog endpoints without retrying aggressively.</p></div>
              <div class="step"><span class="step-no">2</span><h4>Choose a route</h4><p>Uses the official public feed when it is available and allowed. If robots.txt or bot protection blocks it, falls back to crawling product pages via sitemaps.</p></div>
              <div class="step"><span class="step-no">3</span><h4>Collect politely</h4><p>Requests are spaced by the crawl delay (or robots crawl-delay, whichever is larger), with bounded retries and a cancel check between every request.</p></div>
              <div class="step"><span class="step-no">4</span><h4>Normalise &amp; export</h4><p>Each product is stored as one JSON record in SQLite, then flattened into CSV, Excel sheets or a JSON bundle on demand.</p></div>
            </div>
            <div class="table-scroll" style="margin-top:16px">
              <table class="gtable">
                <thead><tr><th>Platform</th><th>Primary route</th><th>Fallback</th><th>Variant detail</th></tr></thead>
                <tbody>
                  <tr><td>Shopify</td><td><code>/products.json</code> paginated at 100 per page, plus <code>/meta.json</code> for store name, currency and estimated count.</td><td>Product sitemap HTML crawl when the feed is disallowed or rate-limited.</td><td>Full variants, options, inventory and images from the feed. HTML fallback is single-variant best effort.</td></tr>
                  <tr><td>WooCommerce</td><td><code>/wp-json/wc/store/v1/products</code> in batches of 100 (total from <code>X-WP-Total</code>).</td><td>Product sitemaps (<code>product-sitemap*.xml</code>, <code>wp-sitemap-posts-product-*.xml</code>) parsed with JSON-LD and WooCommerce markup.</td><td>Variable products are enriched by reading <code>data-product_variations</code> from each product page — the Store API itself does not expose full variations.</td></tr>
                  <tr><td>Generic HTML</td><td>Sitemap discovery, then JSON-LD (<code>Product</code>, <code>ProductGroup</code>, <code>@graph</code>, <code>AggregateOffer</code>, <code>priceSpecification</code>), microdata and Open Graph.</td><td>Bounded homepage and shop-page link discovery when no sitemap works.</td><td>Only as detailed as the page's structured data: <code>hasVariant</code> entries are mapped to variants.</td></tr>
                </tbody>
              </table>
            </div>
          </section>

          <section class="guide-section card" id="responsible">
            <p class="eyebrow small">03 — Etiquette</p>
            <h2>Responsible scraping</h2>
            <p>Cartograph is built to behave like a polite houseguest on someone else's storefront. The defaults are deliberately conservative, and the controls to go faster are yours to use only where you have the right to do so.</p>
            <ul class="hint-list" style="margin-top:12px">
              <li><strong>robots.txt is respected by default.</strong> A wildcard-aware parser applies the longest matching rule, and sitemaps listed in robots.txt are used for discovery.</li>
              <li><strong>Pacing, not hammering.</strong> Requests are spaced by your crawl delay (0.4s by default) or the site's <code>crawl-delay</code>, whichever is larger, and each job runs a single request at a time.</li>
              <li><strong>Bounded retries.</strong> HTTP 429 and transient server errors get a couple of backed-off retries, then a clear error instead of an endless loop.</li>
              <li><strong>Cancel anytime.</strong> Cancellation is checked between requests and during waits; partial results are kept.</li>
              <li><strong>Local by design.</strong> Jobs, logs and products stay in a local SQLite file on this machine. Nothing is uploaded anywhere.</li>
            </ul>
            <p style="margin-top:14px"><strong>Where to draw the line:</strong> only collect publicly visible catalog data, never log in or bypass paywalls, CAPTCHAs or access controls, avoid personal data, and check the store's terms and local law before scraping at scale. Turning off <em>Respect robots.txt</em> is only appropriate when you own the store or have explicit permission.</p>
          </section>

          <section class="guide-section card" id="troubleshooting">
            <p class="eyebrow small">04 — When things go sideways</p>
            <h2>Troubleshooting</h2>
            <p>Failures are written to the job log with the HTTP status and the page involved. These are the usual suspects.</p>
            <div class="table-scroll" style="margin-top:14px">
              <table class="gtable">
                <thead><tr><th>Symptom</th><th>Likely cause</th><th>What to try</th></tr></thead>
                <tbody>
                  <tr><td>HTTP 429 rate-limited</td><td>The network or endpoint is being throttled.</td><td>Wait a few minutes, raise the crawl delay, or retry from another network. Avoid parallel jobs against the same store.</td></tr>
                  <tr><td>HTTP 403 / blocked</td><td>Bot protection, firewall or a disabled endpoint.</td><td>Increase the delay, try again later, or switch to Generic HTML mode if only the API is blocked.</td></tr>
                  <tr><td>“robots.txt disallows…”</td><td>The chosen route is excluded for crawlers.</td><td>Respect it, or use a route that is allowed — Cartograph automatically falls back to sitemap pages when the API is disallowed.</td></tr>
                  <tr><td>No product URLs discovered</td><td>Missing sitemap or unusual product URL structure.</td><td>Force the platform mode that matches the store, enter a specific catalog URL, or check the sitemap in a browser.</td></tr>
                  <tr><td>WooCommerce variants lack prices</td><td>The HTML fallback was used, or variant fetching was turned off.</td><td>Turn on “Fetch variant details from product pages”. In HTML fallback mode only the variations embedded in the page can be read.</td></tr>
                  <tr><td>Generic crawl misses products</td><td>The store renders catalog data client-side or hides it from sitemaps.</td><td>Try forcing Shopify or WooCommerce mode first. Client-side-only stores may not expose enough structured data.</td></tr>
                  <tr><td>Job interrupted by restart</td><td>The server stopped while the job was queued or running.</td><td>Use “Run again” on the job page. Interrupted jobs are marked failed on startup so nothing looks stuck.</td></tr>
                  <tr><td>No products in export</td><td>The job is still running or collected nothing.</td><td>Wait for the first products to arrive, or read the log for the underlying error before re-running.</td></tr>
                </tbody>
              </table>
            </div>
          </section>

          <section class="guide-section card" id="exports">
            <p class="eyebrow small">05 — Taking it with you</p>
            <h2>Exports</h2>
            <p><strong>CSV</strong> is one row per variant: product identity, pricing, stock, two option columns per option (up to ten, with an overflow column), weights, dimensions, image URLs and descriptions. Files are UTF-8 with a BOM so Excel opens them cleanly, and cells that begin with <code>=</code>, <code>+</code>, <code>-</code> or <code>@</code> are prefixed with an apostrophe to neutralise formula injection.</p>
            <p><strong>Excel</strong> (.xlsx) is a formatted workbook with five sheets — <em>Summary</em> (job metadata and headline stats), <em>Products</em>, <em>Variants</em>, <em>Images</em> and <em>Attributes</em> — with frozen header rows, autofilters and adjusted column widths.</p>
            <p><strong>JSON</strong> bundles the job metadata, settings, stats and every full normalised product record, including fields that don't fit neatly into a table such as <code>extra</code>, dimensions as objects and per-image variant IDs.</p>
          </section>

        </div>

        <aside class="guide-side">
          <nav class="toc card" aria-label="On this page">
            <h3>On this page</h3>
            <a href="#/guide">Top</a>
            <a href="#fields" data-guide-jump="fields">What gets extracted</a>
            <a href="#platforms" data-guide-jump="platforms">How platforms are read</a>
            <a href="#responsible" data-guide-jump="responsible">Responsible scraping</a>
            <a href="#troubleshooting" data-guide-jump="troubleshooting">Troubleshooting</a>
            <a href="#exports" data-guide-jump="exports">Exports</a>
          </nav>
          <div class="side-note">
            <h3>Scrape like a guest.</h3>
            <p>Public catalog pages are one thing; accounts, prices behind a login and personal data are another. Stay on the public side of the storefront.</p>
            <p>Small, spaced-out requests are kinder to the store and less likely to get your network blocked.</p>
          </div>
        </aside>
      </div>
    </section>`;
  }

  /* ======================================================================
     Boot
     ====================================================================== */

  function boot() {
    const app = $('app');
    if (app) {
      app.addEventListener('click', onAppClick);
      app.addEventListener('keydown', onAppKeydown);
      // In-page anchor jumps inside the Field guide (SPA-safe: don't change the hash route).
      app.addEventListener('click', (event) => {
        const jump = event.target.closest ? event.target.closest('[data-guide-jump]') : null;
        if (!jump) return;
        event.preventDefault();
        const section = document.getElementById(jump.dataset.guideJump);
        if (section) section.scrollIntoView({ behavior: 'smooth', block: 'start' });
      });
    }
    const drawerRoot = $('drawer-root');
    if (drawerRoot) drawerRoot.addEventListener('click', onDrawerClick);

    // Broken remote images fall back to a neutral placeholder (capture phase: error doesn't bubble).
    document.addEventListener('error', (event) => {
      const el = event.target;
      if (el && el.tagName === 'IMG') {
        el.style.visibility = 'hidden';
        const wrap = el.closest ? el.closest('.thumb, .gallery-main, .gthumb') : null;
        if (wrap) wrap.classList.add('img-broken');
      }
    }, true);

    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && state.drawer && state.drawer.open) {
        event.preventDefault();
        closeDrawer();
      }
    });

    window.addEventListener('hashchange', handleRoute);
    refreshOverview();
    handleRoute();
    setInterval(refreshOverview, 15000);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }

})();
