'use strict';
(() => {
  // Everything shown is set as text, never as HTML.
  const el = (tag, text, cls) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  };
  const list = (items) => {
    const ul = el('ul');
    for (const [text, cls] of items) ul.append(el('li', text, cls));
    return ul;
  };
  const section = (title, items) => [el('h3', title), list(items.length ? items : [['None']])];
  const mark = (value, yes, no) => (value === null ? ["Couldn't check"] : value ? [yes, 'good'] : [no, 'bad']);

  const views = {
    domain: (r) => {
      const reg = r.registration;
      return [
        ...section('Registration', reg ? [[`Registrar: ${reg.registrar || 'not listed'}`], [`Created: ${reg.created || 'not listed'}`], [`Expires: ${reg.expires || 'not listed'}`]] : [['Not available for this domain']]),
        ...section('Email spoofing protection', [mark(r.email_protection.spf, 'SPF is set', 'No SPF record'), mark(r.email_protection.dmarc, 'DMARC is set', 'No DMARC record')]),
        ...Object.entries(r.records).flatMap(([kind, values]) => section(`${kind} records`, values === null ? [["Couldn't check"]] : values.map((v) => [v]))),
      ];
    },
    website: (r) => {
      if (!r.https) return [el('p', r.problem, 'bad')];
      const days = r.certificate.days_left;
      return [
        ...section('Connection', [[`HTTPS works (reply ${r.status})`, 'good'], [`Certificate from ${r.certificate.issuer || 'unknown'}, ${days} days left`, days < 14 ? 'bad' : 'good'], ...(r.redirects_to ? [[`Redirects to ${r.redirects_to}`]] : [])]),
        ...section('Security headers', r.headers.map((h) => [`${h.present ? '✓' : '✕'} ${h.name}. ${h.why}`, h.present ? 'good' : 'bad'])),
      ];
    },
    link: (r) => [
      ...section('Route', r.hops.map((h, i) => [`${i + 1}. ${h.status ?? 'no answer'}  ${h.url}`, h.url.startsWith('http://') ? 'bad' : undefined])),
      el('p', r.complete ? 'That is the final stop.' : "The trace stopped before reaching a final page.", r.complete ? 'good' : 'bad'),
    ],
    network: (r) => {
      const n = r.network;
      return section(r.address, n ? [[`Network: ${n.name || 'not listed'}`], [`Country: ${n.country || 'not listed'}`], [`Range: ${n.start} to ${n.end}`], [`Type: ${n.type || 'not listed'}`]] : [['No registration record available']]);
    },
    archive: (r) => [['Oldest copy', r.oldest], ['Newest copy', r.newest]].flatMap(([title, copy]) => {
      if (!copy) return section(title, []);
      const link = el('a', `${copy.date} (open)`);
      link.href = copy.url;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      const p = el('p');
      p.append(link);
      return [el('h3', title), p];
    }),
  };

  for (const form of document.querySelectorAll('form[data-api]')) {
    const out = form.parentElement.querySelector('.out'), button = form.querySelector('button');
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      button.disabled = true;
      out.replaceChildren(el('p', 'Checking…'));
      try {
        const response = await fetch(`/api/tools/${form.dataset.api}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ domain: form.querySelector('input').value }) });
        const body = await response.json();
        if (!response.ok) throw new Error(body.error?.message);
        out.replaceChildren(...views[form.dataset.api](body));
      } catch (error) {
        out.replaceChildren(el('p', error.message || "That check couldn't run.", 'bad'));
      }
      button.disabled = false;
    });
  }

  const password = document.getElementById('pw');
  password.addEventListener('submit', async (event) => {
    event.preventDefault();
    const out = password.parentElement.querySelector('.out'), field = password.querySelector('input');
    out.replaceChildren(el('p', 'Checking…'));
    try {
      const digest = await crypto.subtle.digest('SHA-1', new TextEncoder().encode(field.value));
      const hex = [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, '0')).join('').toUpperCase();
      const response = await fetch(`https://api.pwnedpasswords.com/range/${hex.slice(0, 5)}`, { headers: { 'Add-Padding': 'true' } });
      if (!response.ok) throw new Error();
      const line = (await response.text()).split('\n').find((l) => l.startsWith(hex.slice(5)));
      const times = line ? Number(line.split(':')[1]) : 0;
      out.replaceChildren(times
        ? el('p', `Found ${times.toLocaleString()} times in breaches. Stop using it and change it everywhere.`, 'bad')
        : el('p', 'Not found in known breaches. That alone doesn’t make it a strong password.', 'good'));
      field.value = '';
    } catch {
      out.replaceChildren(el('p', "Couldn't reach the breach service. Try again.", 'bad'));
    }
  });
})();
