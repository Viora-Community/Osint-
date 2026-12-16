'use strict';
// File metadata and email headers. Everything is read in the browser and shown as text, never as HTML.
(() => {
  const el = (tag, text, cls) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  };
  const section = (title, rows) => {
    const ul = el('ul');
    for (const [text, cls] of rows) ul.append(el('li', text, cls));
    return [el('h3', title), ul];
  };
  const download = (label, blob, name) => {
    const link = el('a', label, 'btn btn-ghost');
    link.href = URL.createObjectURL(blob);
    link.download = name;
    return link;
  };
  const utf8 = new TextDecoder();
  const latin1 = new TextDecoder('latin1');
  const tidy = (s) => s.replace(/[\u0000-\u001f]+/g, ' ').trim().slice(0, 300);
  const MAX_BYTES = 50 * 1024 * 1024;

  // ---- file type from its first bytes ----
  const SIGNATURES = [
    ['JPEG image', [0xff, 0xd8, 0xff], /\.jpe?g$/i], ['PNG image', [0x89, 0x50, 0x4e, 0x47], /\.png$/i],
    ['GIF image', [0x47, 0x49, 0x46, 0x38], /\.gif$/i], ['PDF document', [0x25, 0x50, 0x44, 0x46], /\.pdf$/i],
    ['ZIP or Office file', [0x50, 0x4b, 0x03, 0x04], /\.(zip|docx|xlsx|pptx|odt|ods|odp|apk|jar|epub)$/i],
    ['Windows program', [0x4d, 0x5a], /\.(exe|dll|scr|sys)$/i], ['Linux program', [0x7f, 0x45, 0x4c, 0x46], /(\.so|\.elf|^[^.]+)$/i],
  ];

  // ---- EXIF ----
  const TAGS = {
    main: { 0x010e: 'Description', 0x010f: 'Camera maker', 0x0110: 'Camera model', 0x0131: 'Software', 0x0132: 'Modified', 0x013b: 'Artist', 0x8298: 'Copyright' },
    exif: { 0x829a: 'Exposure time', 0x829d: 'F-number', 0x8827: 'ISO', 0x9003: 'Taken', 0x9004: 'Digitised', 0x9011: 'Time zone', 0x920a: 'Focal length (mm)', 0xa430: 'Camera owner', 0xa431: 'Camera serial number', 0xa434: 'Lens' },
    gps: { 1: 'latRef', 2: 'lat', 3: 'lonRef', 4: 'lon', 5: 'altRef', 6: 'alt', 0x1d: 'date' },
  };
  const SIZES = { 1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 7: 1, 9: 4, 10: 8 };

  function readIfd(view, base, offset, names) {
    const out = {}, little = view.getUint16(base) === 0x4949;
    const start = base + offset;
    if (start + 2 > view.byteLength) return out;
    const count = view.getUint16(start, little);
    for (let n = 0; n < count && start + 14 + n * 12 <= view.byteLength; n++) {
      const at = start + 2 + n * 12;
      const tag = view.getUint16(at, little), type = view.getUint16(at + 2, little), length = view.getUint32(at + 4, little);
      const bytes = (SIZES[type] || 0) * length;
      if (!bytes || bytes > 4096) continue;
      const where = bytes <= 4 ? at + 8 : base + view.getUint32(at + 8, little);
      if (where + bytes > view.byteLength) continue;
      let value;
      if (type === 2) value = tidy(utf8.decode(new Uint8Array(view.buffer, view.byteOffset + where, bytes)));
      else {
        const numbers = [];
        for (let i = 0; i < Math.min(length, 8); i++) {
          const p = where + i * SIZES[type];
          if (type === 3) numbers.push(view.getUint16(p, little));
          else if (type === 4) numbers.push(view.getUint32(p, little));
          else if (type === 9) numbers.push(view.getInt32(p, little));
          else if (type === 5) numbers.push(view.getUint32(p, little) / (view.getUint32(p + 4, little) || 1));
          else if (type === 10) numbers.push(view.getInt32(p, little) / (view.getInt32(p + 4, little) || 1));
          else numbers.push(view.getUint8(p));
        }
        value = numbers.length === 1 ? numbers[0] : numbers;
      }
      if (tag === 0x8769) out.exifAt = value;
      else if (tag === 0x8825) out.gpsAt = value;
      else if (names[tag] !== undefined && value !== '') out[names[tag]] = value;
    }
    return out;
  }

  function readTiff(view, base) {
    if (base + 8 > view.byteLength) return { rows: [] };
    const little = view.getUint16(base) === 0x4949;
    const main = readIfd(view, base, view.getUint32(base + 4, little), TAGS.main);
    const exif = main.exifAt ? readIfd(view, base, main.exifAt, TAGS.exif) : {};
    const gps = main.gpsAt ? readIfd(view, base, main.gpsAt, TAGS.gps) : {};
    delete main.exifAt;
    delete main.gpsAt;
    delete exif.exifAt;
    delete exif.gpsAt;
    if (exif['Exposure time'] > 0 && exif['Exposure time'] < 1) exif['Exposure time'] = `1/${Math.round(1 / exif['Exposure time'])} s`;
    const rows = Object.entries({ ...main, ...exif }).map(([k, v]) => [k, String(v)]);
    const degrees = (v, ref) => (Array.isArray(v) && v.length === 3 ? (v[0] + v[1] / 60 + v[2] / 3600) * (ref === 'S' || ref === 'W' ? -1 : 1) : null);
    const lat = degrees(gps.lat, gps.latRef), lon = degrees(gps.lon, gps.lonRef);
    const place = lat !== null && lon !== null && Math.abs(lat) <= 90 && Math.abs(lon) <= 180 ? { lat: +lat.toFixed(6), lon: +lon.toFixed(6) } : null;
    if (place && typeof gps.alt === 'number') rows.push(['Altitude (m)', String(+(gps.alt * (gps.altRef === 1 ? -1 : 1)).toFixed(1))]);
    return { rows, place };
  }

  function readJpeg(view) {
    for (let at = 2; at + 4 <= view.byteLength && view.getUint8(at) === 0xff;) {
      const marker = view.getUint8(at + 1), size = view.getUint16(at + 2);
      if (marker === 0xda) break;
      if (marker === 0xe1 && at + 18 <= view.byteLength && view.getUint32(at + 4) === 0x45786966) return readTiff(view, at + 10);
      at += 2 + size;
    }
    return { rows: [] };
  }

  function readPng(view) {
    const rows = [];
    let place = null;
    for (let at = 8; at + 12 <= view.byteLength;) {
      const size = view.getUint32(at), kind = latin1.decode(new Uint8Array(view.buffer, at + 4, 4));
      if (at + 12 + size > view.byteLength) break;
      const data = new Uint8Array(view.buffer, at + 8, size);
      if (kind === 'tEXt' || kind === 'iTXt') {
        const parts = utf8.decode(data.subarray(0, 4096)).split('\u0000').filter(Boolean);
        if (parts.length > 1) rows.push([tidy(parts[0]), tidy(parts.slice(1).join(' '))]);
      } else if (kind === 'eXIf') {
        const found = readTiff(view, at + 8);
        rows.push(...found.rows);
        place = found.place;
      }
      at += 12 + size;
    }
    return { rows, place };
  }

  // Only plain (uncompressed, unencrypted) PDF info entries are readable this way.
  function readPdf(buffer) {
    const text = latin1.decode(buffer);
    const rows = [];
    for (const key of ['Title', 'Author', 'Subject', 'Keywords', 'Creator', 'Producer', 'CreationDate', 'ModDate']) {
      const found = [...text.matchAll(new RegExp(`/${key}\\s*\\(((?:\\\\.|[^\\\\)]){0,300})\\)`, 'g'))].pop();
      if (!found) continue;
      let value = found[1].replace(/\\([()\\])/g, '$1');
      if (value.startsWith('þÿ')) value = new TextDecoder('utf-16be').decode(Uint8Array.from(value.slice(2), (c) => c.charCodeAt(0)));
      if (tidy(value)) rows.push([key, tidy(value)]);
    }
    return { rows };
  }

  // Office files are ZIPs; their properties live in docProps/*.xml.
  async function readOffice(buffer) {
    const view = new DataView(buffer), rows = [];
    let end = view.byteLength - 22;
    while (end >= 0 && end > view.byteLength - 65558 && view.getUint32(end, true) !== 0x06054b50) end--;
    if (end < 0 || view.getUint32(end, true) !== 0x06054b50) return { rows };
    let at = view.getUint32(end + 16, true);
    for (let n = view.getUint16(end + 10, true); n > 0 && at + 46 <= view.byteLength; n--) {
      const method = view.getUint16(at + 10, true), size = view.getUint32(at + 20, true), nameLength = view.getUint16(at + 28, true);
      const local = view.getUint32(at + 42, true);
      const name = utf8.decode(new Uint8Array(buffer, at + 46, nameLength));
      at += 46 + nameLength + view.getUint16(at + 30, true) + view.getUint16(at + 32, true);
      if (!['docProps/core.xml', 'docProps/app.xml'].includes(name) || size > 100000) continue;
      const start = local + 30 + view.getUint16(local + 26, true) + view.getUint16(local + 28, true);
      let blob = new Blob([new Uint8Array(buffer, start, size)]);
      if (method === 8) {
        // Stop early if a tiny entry expands into something huge.
        const reader = blob.stream().pipeThrough(new DecompressionStream('deflate-raw')).getReader();
        const chunks = [];
        for (let total = 0; total < 200000;) {
          const { done, value } = await reader.read();
          if (done) break;
          chunks.push(value);
          total += value.length;
        }
        reader.cancel();
        blob = new Blob(chunks);
      }
      const xml = new DOMParser().parseFromString(await blob.text(), 'application/xml');
      for (const node of xml.documentElement.children) {
        if (!node.children.length && tidy(node.textContent)) rows.push([node.localName, tidy(node.textContent)]);
      }
    }
    return { rows };
  }

  const meta = document.getElementById('meta');
  let latest = 0;
  meta.querySelector('input').addEventListener('change', async (event) => {
    const file = event.target.files[0], out = meta.parentElement.querySelector('.out');
    const run = ++latest;
    if (!file) return;
    if (file.size > MAX_BYTES) return out.replaceChildren(el('p', 'Choose a file under 50 MB.', 'bad'));
    out.replaceChildren(el('p', 'Reading…'));
    try {
      const buffer = await file.arrayBuffer();
      const bytes = new Uint8Array(buffer);
      const match = SIGNATURES.find(([, magic]) => magic.every((b, i) => bytes[i] === b));
      const hash = [...new Uint8Array(await crypto.subtle.digest('SHA-256', buffer))].map((b) => b.toString(16).padStart(2, '0')).join('');
      const basics = [['Name', file.name], ['Size', `${file.size.toLocaleString()} bytes`], ['Type', match ? match[0] : 'Not recognised'], ['SHA-256', hash]];
      const type = match?.[0] || '';
      const nodes = [];
      if (match && !match[2].test(file.name)) nodes.push(el('p', `Warning: the name doesn't match the contents, which look like a ${match[0]}.`, 'bad'));

      let found = { rows: [] }, unreadable = false;
      try {
        if (type === 'JPEG image') found = readJpeg(new DataView(buffer));
        else if (type === 'PNG image') found = readPng(new DataView(buffer));
        else if (type === 'PDF document') found = readPdf(buffer);
        else if (type === 'ZIP or Office file') found = await readOffice(buffer);
      } catch {
        unreadable = true;
      }

      let clean = null;
      if (file.type.startsWith('image/')) {
        try {
          const image = await createImageBitmap(file);
          basics.push(['Dimensions', `${image.width} × ${image.height}`]);
          if (type === 'JPEG image' || type === 'PNG image' || file.type === 'image/webp') {
            const canvas = el('canvas');
            canvas.width = image.width;
            canvas.height = image.height;
            canvas.getContext('2d').drawImage(image, 0, 0);
            const format = type === 'JPEG image' ? 'image/jpeg' : 'image/png';
            clean = await new Promise((done) => canvas.toBlob(done, format, 0.92));
          }
        } catch { /* the details above still stand */ }
      }
      if (run !== latest) return;

      nodes.push(...section('File', basics.map(([k, v]) => [`${k}: ${v}`])));
      nodes.push(...section('Metadata', unreadable ? [['The metadata is damaged and could not be read.', 'bad']]
        : found.rows.length ? found.rows.map(([k, v]) => [`${k}: ${v}`]) : [['None found. Compressed or encrypted details may not be readable here.']]));
      if (found.place) {
        const { lat, lon } = found.place;
        nodes.push(...section('Location', [[`${lat}, ${lon}`, 'bad']]));
        const map = el('a', 'Open on map', 'btn btn-ghost');
        map.href = `https://www.openstreetmap.org/?mlat=${lat}&mlon=${lon}#map=15/${lat}/${lon}`;
        map.target = '_blank';
        map.rel = 'noopener noreferrer';
        nodes.push(map);
      }
      const report = { file: Object.fromEntries(basics), metadata: found.rows, location: found.place || null };
      nodes.push(download('Save report', new Blob([JSON.stringify(report, null, 2)], { type: 'application/json' }), 'metadata-report.json'));
      if (clean) nodes.push(download('Download clean copy', clean, clean.type === 'image/jpeg' ? 'clean-photo.jpg' : 'clean-photo.png'));
      out.replaceChildren(...nodes);
    } catch {
      if (run === latest) out.replaceChildren(el('p', "That file couldn't be read.", 'bad'));
    }
  });

  // ---- email headers ----
  const mail = document.getElementById('mail');
  mail.addEventListener('submit', (event) => {
    event.preventDefault();
    const out = mail.parentElement.querySelector('.out');
    const head = mail.querySelector('textarea').value.slice(0, 200000).replace(/\r/g, '').trim().split('\n\n')[0].replace(/\n[ \t]+/g, ' ');
    const headers = head.split('\n').map((line) => /^([!-9;-~]+):\s*(.*)$/.exec(line)).filter(Boolean).map((m) => [m[1].toLowerCase(), m[2]]);
    const all = (name) => headers.filter(([k]) => k === name).map(([, v]) => v);
    const one = (name) => all(name)[0] || '';
    if (!one('from') && !all('received').length) return out.replaceChildren(el('p', "Those don't look like email headers.", 'bad'));
    const domain = (value) => (/@([A-Za-z0-9.-]+)/.exec(/<([^>]*)>/.exec(value)?.[1] || value)?.[1] || '').toLowerCase();
    // Only the topmost result header is added by your own provider; lower ones can be forged.
    const auth = one('authentication-results');
    const checks = ['spf', 'dkim', 'dmarc'].map((name) => {
      const result = new RegExp(`\\b${name}=(\\w+)`, 'i').exec(auth)?.[1]?.toLowerCase();
      return [`${name.toUpperCase()}: ${result || 'not reported'}`, result === 'pass' ? 'good' : result ? 'bad' : undefined];
    });
    const warnings = ['reply-to', 'return-path']
      .filter((name) => domain(one(name)) && domain(one('from')) && domain(one(name)) !== domain(one('from')))
      .map((name) => [`${name === 'reply-to' ? 'Replies go' : 'Bounces go'} to ${domain(one(name))}, not ${domain(one('from'))}.`, 'bad']);
    const route = all('received').reverse().map((value, i) => [`${i + 1}. ${tidy(value)}`]);
    out.replaceChildren(
      ...section('Message', ['from', 'reply-to', 'return-path', 'subject', 'date', 'message-id'].filter((n) => one(n)).map((n) => [`${n}: ${tidy(one(n))}`])),
      ...section('Sender checks', checks),
      ...section('Warnings', warnings.length ? warnings : [['No address mismatches. That alone doesn’t make it safe.']]),
      ...section('Route, oldest first', route.length ? route : [['None listed']]),
    );
  });
})();
