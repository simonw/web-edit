// Uploads that survive unreliable connections: a file is split into pieces, which are
// compressed, sent in a random order and retried until the server has recorded them all.
const PARALLEL = 4;
const MAX_RETRY_DELAY = 20_000;
const HEADERS = { "X-Web-Edit": "1" };

const retryable = (status) => status === 0 || status === 408 || status === 422 || status === 429 || status >= 500;

export function discardUpload(id) {
  fetch(`./api/uploads/${id}`, { method: "DELETE", headers: HEADERS }).catch(() => {});
}

async function compress(bytes) {
  if (!window.CompressionStream) return null;
  try {
    const stream = new Blob([bytes]).stream().pipeThrough(new CompressionStream("gzip"));
    return await new Response(stream).arrayBuffer();
  } catch { return null; }
}

export class PieceUpload {
  constructor(file, path, version, { onStart, onProgress }) {
    Object.assign(this, { file, path, version, onStart, onProgress });
    this.requests = new Set();
    this.sleepers = new Set();
    this.inFlight = new Map();
    this.stopped = null;
    this.failing = 0;
    // Totals for pieces sent by this attempt, to report the compression achieved.
    this.sent = 0; this.raw = 0;
    // Doubled after each stall, so a slow connection is never cut off forever.
    this.stallTimeout = 45_000;
  }

  pause() { this.stop(Object.assign(new Error("Paused"), { paused: true })); }

  stop(error) {
    this.stopped ||= error;
    for (const xhr of this.requests) xhr.abort();
    for (const wake of this.sleepers) wake();
  }

  async run() {
    const online = () => { for (const wake of this.sleepers) wake(); };
    window.addEventListener("online", online);
    try {
      for (let attempt = 1; ; attempt++) {
        try { return await this.attempt(); }
        catch (error) {
          // The server lost some or all of the pieces, so ask again what it has.
          if (!error.data?.restart || attempt === 5) throw error;
          this.stopped = null; this.failing = 0;
        }
      }
    } finally { window.removeEventListener("online", online); }
  }

  async attempt() {
    const { file, path, version } = this;
    const upload = await this.persist(() => this.json("POST", "./api/uploads", { path, version, name: file.name, size: file.size, modified: Math.round(file.lastModified) }));
    this.upload = upload;
    this.onStart(upload.id);
    this.done = new Set(upload.received);
    this.pool = Array.from({ length: upload.pieces }, (_, index) => index).filter((index) => !this.done.has(index));
    this.report();
    const workers = Array.from({ length: PARALLEL }, () => this.work().catch((error) => { this.stop(error); }));
    await Promise.all(workers);
    this.check();
    this.onProgress({ percent: 100, saving: true });
    const result = await this.persist(() => this.json("POST", `./api/uploads/${upload.id}`, { version }));
    discardUpload(upload.id);
    return result;
  }

  check() { if (this.stopped) throw this.stopped; }

  async work() {
    let failures = 0;
    while (this.pool.length) {
      this.check();
      const [index] = this.pool.splice(Math.floor(Math.random() * this.pool.length), 1);
      try {
        try { await this.sendPiece(index); } finally { this.inFlight.delete(index); }
        this.done.add(index);
        if (failures) { failures = 0; this.failing--; }
        this.report();
      } catch (error) {
        this.check();
        if (!error.retry) throw error;
        this.pool.push(index);
        if (!failures++) this.failing++;
        this.report();
        await this.delay(failures);
      }
    }
  }

  async sendPiece(index) {
    const start = index * this.upload.piece_size;
    let bytes;
    try { bytes = await this.file.slice(start, start + this.upload.piece_size).arrayBuffer(); }
    catch { throw new Error("This file could not be read. Choose it again."); }
    const raw = bytes.byteLength;
    const compressed = await compress(bytes);
    const headers = {};
    this.inFlight.set(index, 0); this.report();
    // Files such as zips and photos do not shrink, so those pieces are sent as they are.
    if (compressed && compressed.byteLength < raw) { bytes = compressed; headers["Content-Encoding"] = "gzip"; }
    this.check();
    await this.request("PUT", `./api/uploads/${this.upload.id}/${index}`, bytes, headers, (fraction) => {
      this.inFlight.set(index, fraction * raw); this.report();
    });
    this.sent += bytes.byteLength; this.raw += raw;
  }

  report() {
    const { size } = this.file, { piece_size: pieceSize, pieces } = this.upload;
    let bytes = 0;
    for (const index of this.done) bytes += Math.min(pieceSize, size - index * pieceSize);
    for (const [index, partial] of this.inFlight) if (!this.done.has(index)) bytes += partial;
    this.onProgress({ percent: size ? Math.min(99, Math.floor(bytes / size * 100)) : 0, done: this.done.size, total: pieces, retrying: this.failing > 0, received: this.done, sending: this.inFlight });
  }

  async persist(send) {
    for (let failures = 1; ; failures++) {
      this.check();
      try { return await send(); }
      catch (error) {
        this.check();
        if (!error.retry) throw error;
        await this.delay(failures);
      }
    }
  }

  delay(failures) {
    const limit = Math.min(MAX_RETRY_DELAY, 500 * 2 ** failures);
    return new Promise((resolve) => {
      const wake = () => { clearTimeout(timer); this.sleepers.delete(wake); resolve(); };
      const timer = setTimeout(wake, limit * (0.5 + Math.random() / 2));
      this.sleepers.add(wake);
    });
  }

  json(method, url, body) { return this.request(method, url, JSON.stringify(body), { "Content-Type": "application/json" }); }

  request(method, url, body, headers, onFraction) {
    // XMLHttpRequest because fetch does not report upload progress.
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      let timer;
      const watch = () => {
        clearTimeout(timer);
        timer = setTimeout(() => { this.stallTimeout = Math.min(this.stallTimeout * 2, 600_000); xhr.abort(); }, this.stallTimeout);
      };
      xhr.open(method, url);
      for (const [name, value] of Object.entries({ ...HEADERS, ...headers })) xhr.setRequestHeader(name, value);
      xhr.upload.addEventListener("progress", (event) => { watch(); if (event.lengthComputable && event.total) onFraction?.(event.loaded / event.total); });
      xhr.addEventListener("loadend", () => {
        clearTimeout(timer); this.requests.delete(xhr);
        let data = null;
        try { data = JSON.parse(xhr.responseText); } catch { /* Handled below. */ }
        if (xhr.status >= 200 && xhr.status < 300 && data) return resolve(data);
        const ok = xhr.status >= 200 && xhr.status < 300;
        reject(Object.assign(new Error(data?.error || `Upload failed (${xhr.status}).`), { status: xhr.status, data, retry: ok || retryable(xhr.status) }));
      });
      this.requests.add(xhr); watch(); xhr.send(body);
    });
  }
}
