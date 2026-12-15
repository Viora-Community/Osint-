'use strict';
(() => {
  const $ = (id) => document.getElementById(id);
  const form = $('search'), input = $('username'), button = form.querySelector('button');
  const field = $('field'), stage = $('home'), results = $('results');
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const USERNAME = /^[A-Za-z0-9_](?:[A-Za-z0-9._-]{0,37}[A-Za-z0-9_])?$/;
  const LABEL = { found: 'Found', not_found: 'Not found', unverified: "Couldn't verify", invalid: 'Not allowed' };
  const PAGE = 60;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  let siteCount = 0;
  let run = 0;          // increments to abandon an older polling loop
  let jobId = null;     // set while a search is running
  let report = null;    // the finished search
  let filter = 'found';
  let shown = PAGE;

  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  };

  async function api(path, options) {
    const response = await fetch(path, options);
    const body = await response.json().catch(() => null);
    if (!response.ok || !body) {
      const failure = new Error(body?.error?.message || `The server replied with an error (${response.status}). Try again.`);
      failure.status = response.status;
      throw failure;
    }
    return body;
  }

  function setView(view) {
    document.body.dataset.view = view;
    $('scan').hidden = view !== 'scan';
    $('live').hidden = view !== 'scan';
    results.hidden = view !== 'results';
    stage.classList.toggle('scanning-stage', view === 'scan');
    form.classList.toggle('scanning', view === 'scan');
    form.classList.remove('resolving');
    input.readOnly = view === 'scan';
    button.disabled = view === 'scan';
    button.querySelector('.go-label').textContent = view === 'scan' ? 'Searching' : 'Search';
  }

  // Glide the search bar from where it was to where the new layout puts it.
  function glide(change) {
    const from = form.getBoundingClientRect().top + scrollY;
    change();
    scrollTo({ top: 0, behavior: 'instant' });
    const delta = from - form.getBoundingClientRect().top;
    if (!reduced.matches && Math.abs(delta) > 4) {
      form.animate([{ transform: `translateY(${delta}px)` }, { transform: 'none' }],
        { duration: 700, easing: 'cubic-bezier(.22,1,.36,1)' });
    }
  }

  function drawField(count) {
    field.replaceChildren(...Array.from({ length: count }, () => document.createElement('i')));
  }

  function fail(message) {
    $('form-error').textContent = message;
    form.classList.remove('shake');
    void form.offsetWidth;
    form.classList.add('shake');
  }

  function icon(item) {
    const box = el('span', 'icon', item.site.charAt(0).toUpperCase());
    box.setAttribute('aria-hidden', 'true');
    try {
      const img = new Image(20, 20);
      img.referrerPolicy = 'no-referrer';
      img.alt = '';
      img.addEventListener('load', () => box.replaceChildren(img), { once: true });
      img.src = `https://icons.duckduckgo.com/ip3/${new URL(item.url_main).hostname}.ico`;
    } catch { /* keep the letter */ }
    return box;
  }

  function skeletons() {
    return Array.from({ length: 6 }, () => {
      const tile = el('div', 'tile skel'), lines = el('div');
      lines.append(el('span'), el('span'));
      tile.append(el('i', 'icon'), lines);
      return tile;
    });
  }

  // ---------- Searching ----------
  async function search(username, push = true) {
    const mine = ++run;
    const started = performance.now();
    $('form-error').textContent = '';
    button.disabled = true;

    let job;
    try {
      job = await api('/api/search', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username }),
      });
    } catch (error) {
      if (mine !== run) return;
      glide(() => setView('home'));
      return fail(error.status ? error.message : "Couldn't reach the server. Check your connection and try again.");
    }
    if (mine !== run) return void api(`/api/search/${job.id}`, { method: 'DELETE' }).catch(() => {});

    jobId = job.id;
    input.value = job.username;
    input.blur();
    drawField(job.total);
    $('scan-total').textContent = job.total;
    $('scan-done').textContent = '0';
    $('live-found').textContent = '0';
    $('scan-status').textContent = `Scanning for ${job.username}`;
    $('bar-fill').style.transform = 'scaleX(0)';
    $('live-grid').replaceChildren(...skeletons());
    glide(() => setView('scan'));
    if (push) history.pushState({ view: 'scan' }, '', '#search');

    // Dots light in a scattered order so progress reads as a scan, not a fill.
    const order = [...field.children].map((dot) => [Math.random(), dot]).sort((a, b) => a[0] - b[0]).map((p) => p[1]);
    const all = [];
    let since = 0, painted = 0, matches = 0, errors = 0;

    while (mine === run) {
      let update;
      try {
        update = await api(`/api/search/${job.id}?since=${since}`);
        errors = 0;
      } catch (error) {
        if (mine !== run) return;
        if (error.status === 404 || ++errors >= 6) {
          jobId = null;
          glide(() => setView('home'));
          return fail(error.status === 404 ? error.message : 'Lost the connection to the server. Try the search again.');
        }
        $('scan-status').textContent = 'Connection problem. Retrying';
        await sleep(1500);
        continue;
      }
      if (mine !== run) return;

      since = update.next;
      for (const item of update.results) {
        all.push(item);
        order[painted++]?.classList.add(item.status);
        if (item.status !== 'found') continue;
        const tile = el('div', 'tile pop'), text = el('div');
        text.append(el('b', '', item.site), el('small', '', 'Profile found'));
        tile.append(icon(item), text);
        const grid = $('live-grid');
        grid.querySelectorAll('.skel').length && grid.lastElementChild.remove();
        grid.prepend(tile);
        while (grid.children.length > 6) grid.lastElementChild.remove();
        matches++;
      }
      const percent = update.total ? Math.round((update.completed / update.total) * 100) : 100;
      $('scan-done').textContent = update.completed;
      $('live-found').textContent = matches;
      $('bar-fill').style.transform = `scaleX(${percent / 100})`;
      $('bar').setAttribute('aria-valuenow', percent);
      if (update.results.length) {
        $('scan-status').textContent = `Scanning ${update.results.at(-1).site} and others`;
      }

      if (update.state !== 'running') {
        jobId = null;
        if (update.state === 'failed') {
          glide(() => setView('home'));
          return fail('The search stopped because of a server error. Try again.');
        }
        report = { username: update.username, state: update.state, total: update.total,
                   duration: update.duration, counts: update.counts, results: all,
                   finished_at: new Date().toISOString() };
        $('scan-status').textContent = 'Search complete';
        await sleep(Math.max(500, 1800 - (performance.now() - started)));
        if (mine !== run) return;
        form.classList.add('resolving');
        await sleep(reduced.matches ? 0 : 420);
        if (mine !== run) return;
        showResults();
        history.replaceState({ view: 'results' }, '', '#results');
        return;
      }
      await sleep(600);
    }
  }

  function goHome() {
    run++;
    if (jobId) api(`/api/search/${jobId}`, { method: 'DELETE' }).catch(() => {});
    jobId = null;
    setView('home');
    drawField(siteCount);
  }

  // ---------- Results ----------
  function count(node, target, decimals = 0) {
    if (reduced.matches) return void (node.textContent = target.toFixed(decimals));
    const start = performance.now();
    const step = (now) => {
      const t = Math.min(1, (now - start) / 900);
      node.textContent = (target * (1 - (1 - t) ** 3)).toFixed(decimals);
      if (t < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  }

  function showResults() {
    const { counts } = report;
    setView('results');
    scrollTo({ top: 0, behavior: 'instant' });
    results.classList.remove('enter');
    void results.offsetWidth;
    results.classList.add('enter');

    $('results-title').textContent = counts.found
      ? `${counts.found} ${counts.found === 1 ? 'match' : 'matches'} for ${report.username}`
      : `No matches for ${report.username}`;
    const notes = [];
    if (report.state === 'timed_out') notes.push('The search hit its time limit, so some sites were not checked.');
    if (counts.unverified) notes.push(`${counts.unverified} ${counts.unverified === 1 ? "site" : "sites"} couldn't be verified.`);
    $('results-note').textContent = notes.join(' ') || 'Every eligible site gave an answer.';
    $('s-user').textContent = report.username;
    $('s-user').title = report.username;
    $('s-total').textContent = `of ${report.total}`;
    count($('s-found'), counts.found);
    count($('s-checked'), counts.found + counts.not_found);
    count($('s-time'), report.duration, 1);

    filter = counts.found ? 'found' : 'all';
    shown = PAGE;
    $('filter').value = '';
    $('sort').value = 'az';
    renderTabs();
    render();
    $('results-title').focus({ preventScroll: true });
  }

  function renderTabs() {
    const tabs = [['found', 'Found'], ['not_found', 'Not found'], ['unverified', "Couldn't verify"],
                  ['invalid', 'Not allowed'], ['all', 'All']]
      .filter(([key]) => key !== 'invalid' || report.counts.invalid);
    $('tabs').replaceChildren(...tabs.map(([key, label]) => {
      const tab = el('button', '', label);
      tab.type = 'button';
      tab.dataset.key = key;
      tab.setAttribute('aria-pressed', key === filter);
      tab.append(el('b', '', key === 'all' ? report.results.length : report.counts[key]));
      tab.addEventListener('click', () => {
        filter = key;
        shown = PAGE;
        for (const other of $('tabs').children) other.setAttribute('aria-pressed', other === tab);
        render();
      });
      return tab;
    }));
  }

  function visible() {
    const query = $('filter').value.trim().toLowerCase();
    const sort = $('sort').value;
    const byName = (a, b) => a.site.localeCompare(b.site, 'en', { sensitivity: 'base' });
    const rank = { found: 0, unverified: 1, not_found: 2, invalid: 3 };
    return report.results
      .filter((r) => (filter === 'all' || r.status === filter) && r.site.toLowerCase().includes(query))
      .sort({
        az: byName,
        za: (a, b) => byName(b, a),
        fast: (a, b) => (a.response_time_ms ?? Infinity) - (b.response_time_ms ?? Infinity) || byName(a, b),
        status: (a, b) => rank[a.status] - rank[b.status] || byName(a, b),
      }[sort]);
  }

  const safeUrl = (url) => (/^https?:\/\//i.test(url) ? url : '');

  function card(item) {
    const li = el('li', 'card'), top = el('div', 'card-top');
    top.append(icon(item), el('h3', '', item.site), el('span', `pill ${item.status}`, LABEL[item.status]));
    li.append(top);
    const url = safeUrl(item.url);
    if (url) {
      const line = el('p', 'url', url.replace(/^https?:\/\/(www\.)?/, ''));
      line.title = url;
      li.append(line);
    }
    if (item.reason) li.append(el('p', 'why', item.reason));
    if (url && (item.status === 'found' || item.status === 'unverified')) {
      const link = el('a', 'btn btn-ghost', item.status === 'found' ? 'Open profile' : 'Check it yourself');
      link.href = url;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      link.setAttribute('aria-label', `${link.textContent} on ${item.site}`);
      li.append(link);
    }
    return li;
  }

  function render() {
    const list = visible();
    $('cards').replaceChildren(...list.slice(0, shown).map(card));
    $('more').hidden = list.length <= shown;
    $('more').textContent = `Show more (${list.length - shown} left)`;
    $('empty').hidden = list.length > 0;
    const searching = $('filter').value.trim();
    $('empty-title').textContent = searching ? 'No sites match that filter' : 'Nothing in this group';
    $('empty-text').textContent = searching ? 'Clear the filter box or try a shorter site name.' : 'Choose another status above to see the other sites.';
  }

  // ---------- Copy and export ----------
  let toastTimer;
  function toast(message) {
    $('toast').textContent = message;
    $('toast').classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => $('toast').classList.remove('show'), 2400);
  }

  async function copy() {
    const list = visible();
    if (!list.length) return toast('There are no results to copy in this view.');
    const text = list.map((r) => `${r.site}\t${LABEL[r.status]}\t${r.url}`).join('\n');
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      const area = el('textarea', 'sr', text);
      document.body.append(area);
      area.select();
      const ok = document.execCommand('copy');
      area.remove();
      if (!ok) return toast("Your browser blocked copying. Use an export instead.");
    }
    toast(`Copied ${list.length} ${list.length === 1 ? 'result' : 'results'}`);
  }

  function download(extension, type, content) {
    const link = el('a');
    link.href = URL.createObjectURL(new Blob([content], { type }));
    link.download = `sherlock-${report.username}.${extension}`;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    toast(`Exported ${link.download}`);
  }

  // Quote every cell, and defuse values a spreadsheet would run as a formula.
  const cell = (value) => {
    let text = String(value ?? '');
    if (/^[=+\-@\t\r]/.test(text)) text = `'${text}`;
    return `"${text.replaceAll('"', '""')}"`;
  };

  $('copy').addEventListener('click', copy);
  $('json').addEventListener('click', () => download('json', 'application/json', JSON.stringify(report, null, 2)));
  $('csv').addEventListener('click', () => {
    const keys = ['site', 'status', 'url', 'url_main', 'http_status', 'response_time_ms', 'reason'];
    const rows = report.results.map((r) => keys.map((k) => cell(r[k])).join(','));
    download('csv', 'text/csv;charset=utf-8', [['username', ...keys].join(','), ...rows.map((r) => `${cell(report.username)},${r}`)].join('\r\n'));
  });
  $('filter').addEventListener('input', () => { shown = PAGE; render(); });
  $('sort').addEventListener('change', render);
  $('more').addEventListener('click', () => { shown += PAGE; render(); });
  $('again').addEventListener('click', () => {
    goHome();
    history.pushState({ view: 'home' }, '', location.pathname);
    scrollTo({ top: 0, behavior: 'instant' });
    input.value = '';
    input.focus();
  });
  $('cancel').addEventListener('click', () => {
    goHome();
    history.replaceState({ view: 'home' }, '', location.pathname);
    toast('Search cancelled');
    input.focus();
  });

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    if (button.disabled) return;
    const username = input.value.trim().replace(/^@/, '');
    if (!username) return fail('Enter a username to search.'), input.focus();
    if (!USERNAME.test(username) || username.includes('..')) {
      return fail("Use letters, numbers, dots, hyphens or underscores. It can't start or end with a dot or hyphen.");
    }
    search(username);
  });
  input.addEventListener('input', () => { $('form-error').textContent = ''; });

  addEventListener('popstate', (event) => {
    if (event.state?.view === 'results' && report) return showResults();
    if (document.body.dataset.view !== 'home') goHome();
  });

  // ---------- Navigation ----------
  const menu = document.querySelector('.menu'), links = $('links');
  const toggleMenu = (open) => { menu.setAttribute('aria-expanded', open); links.classList.toggle('open', open); };
  menu.addEventListener('click', () => toggleMenu(menu.getAttribute('aria-expanded') !== 'true'));
  addEventListener('keydown', (e) => { if (e.key === 'Escape') toggleMenu(false); });
  document.querySelectorAll('[data-nav]').forEach((link) => link.addEventListener('click', (event) => {
    event.preventDefault();
    toggleMenu(false);
    if (document.body.dataset.view !== 'home') {
      goHome();
      history.pushState({ view: 'home' }, '', location.pathname);
    }
    const id = link.getAttribute('href').slice(1);
    if (id === 'home') scrollTo({ top: 0 });
    else $(id).scrollIntoView();
  }));

  // ---------- Typed placeholder ----------
  async function typePlaceholder() {
    const examples = ['jane.doe', 'pixel_fox', 'night-owl42'];
    for (let i = 0; !reduced.matches; i = (i + 1) % examples.length) {
      const word = examples[i];
      for (let n = 1; n <= word.length; n++) { input.placeholder = `Try ${word.slice(0, n)}`; await sleep(75); }
      await sleep(1600);
      for (let n = word.length; n >= 0; n--) { input.placeholder = `Try ${word.slice(0, n)}`; await sleep(35); }
      await sleep(300);
    }
  }

  history.replaceState({ view: 'home' }, '', location.pathname + (['#search', '#results'].includes(location.hash) ? '' : location.hash));
  typePlaceholder();
  api('/api/config').then((config) => {
    siteCount = config.site_count;
    if (document.body.dataset.view === 'home') drawField(siteCount);
    $('field-note').textContent = `One dot for each of the ${siteCount} sites in this search.`;
    document.querySelector('[data-github]').href = config.github_url;
  }).catch(() => { $('field-note').textContent = "Couldn't load the site list. Reload the page to try again."; });
})();
