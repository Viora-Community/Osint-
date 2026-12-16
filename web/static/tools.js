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

  // Says what kinds of hidden detail a JPEG holds, without showing the location itself.
  function exifSummary(buffer) {
    const view = new DataView(buffer);
    const found = [];
    if (view.byteLength < 4 || view.getUint16(0) !== 0xffd8) return found;
    for (let at = 2; at + 4 <= view.byteLength && view.getUint8(at) === 0xff;) {
      const marker = view.getUint8(at + 1), size = view.getUint16(at + 2);
      if (marker === 0xda) break;
      const tiff = at + 10;
      if (marker === 0xe1 && tiff + 8 <= view.byteLength && view.getUint32(at + 4) === 0x45786966) {
        const little = view.getUint16(tiff) === 0x4949;
        const ifd = tiff + view.getUint32(tiff + 4, little);
        const count = ifd + 2 <= view.byteLength ? view.getUint16(ifd, little) : 0;
        const tags = new Set();
        for (let n = 0; n < count && ifd + 14 + n * 12 <= view.byteLength; n++) tags.add(view.getUint16(ifd + 2 + n * 12, little));
        if (tags.has(0x8825)) found.push('Location (GPS)');
        if (tags.has(0x010f) || tags.has(0x0110)) found.push('Camera or phone model');
        if (tags.has(0x0132) || tags.has(0x8769)) found.push('Date and camera settings');
        if (!found.length) found.push('Other photo details');
      }
      at += 2 + size;
    }
    return found;
  }

  const photo = document.getElementById('photo');
  photo.querySelector('input').addEventListener('change', async (event) => {
    const file = event.target.files[0], out = photo.parentElement.querySelector('.out');
    if (!file) return;
    try {
      const found = exifSummary(await file.arrayBuffer());
      const image = await createImageBitmap(file);
      const canvas = el('canvas');
      canvas.width = image.width;
      canvas.height = image.height;
      canvas.getContext('2d').drawImage(image, 0, 0);
      const type = file.type === 'image/jpeg' ? 'image/jpeg' : 'image/png';
      const clean = await new Promise((done) => canvas.toBlob(done, type, 0.92));
      const link = el('a', 'Download clean copy', 'btn btn-ghost');
      link.href = URL.createObjectURL(clean);
      link.download = type === 'image/jpeg' ? 'clean-photo.jpg' : 'clean-photo.png';
      const summary = file.type !== 'image/jpeg' ? el('p', 'Hidden details can only be listed for JPEG photos. The clean copy removes them for any type.')
        : found.length ? list(found.map((f) => [`Contains: ${f}`, 'bad'])) : el('p', 'No camera details found.', 'good');
      out.replaceChildren(summary, link);
    } catch {
      out.replaceChildren(el('p', "That file couldn't be read as a photo.", 'bad'));
    }
  });
})();
