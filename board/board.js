(function () {
  // ------------------------------------------------------------------ config
  const ROWS = 14;
  const COLS = {
    flight: 5,
    origin: 10,
    destination: 16,
    note: 24,
    status: 10,
    time: 8
  };
  const VIEW_MS = 4000;

  // Mechanical limits
  const MAX_ACTIVE_ROWS = 2;      // at most two rows flip at the same time
  const FULL_ROT_MS = 4000;       // any drum sweep completes within 4s
  const STEP_MIN_MS = 38;         // fastest plate fall (~26 plates/s)
  const STEP_MAX_MS = 80;         // slowest plate fall (~12 plates/s)
  const CHAR_STAGGER_MS = 55;     // cascade start offset per character column
  const TICK_MS = 25;             // scheduler tick
  const SOUND_MIN_GAP_MS = 28;    // global click throttle

  // Split-flap drum alphabet (space first — blank plates exist on real drums)
  const ALPHA = " ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789:.·-/%#+";
  const IDX = {};
  for (let i = 0; i < ALPHA.length; i++) IDX[ALPHA[i]] = i;
  function idxOf(ch) {
    return IDX[ch] !== undefined ? IDX[ch] : 0;
  }

  const VIEWS = [
    { id: "departures", name: "DEPARTURES", hint: "ALL ACTIVE ROWS", match: () => true },
    { id: "alerts", name: "ALERTS", hint: "CRITICAL AND DELAYED", match: (r) => r.severity === "crit" || r.severity === "warn" },
    { id: "hosts", name: "HOSTS AND MONITORS", hint: "KUMA · PROM · GRAFANA · TCP", match: (r) => ["KUMA","PROM","GRAFANA","HOST","HOSTS"].indexOf(r.origin) >= 0 },
    { id: "notices", name: "NOTICES", hint: "NTFY FEED", match: (r) => r.origin === "NTFY" },
    { id: "local", name: "GARAGE AND WEATHER", hint: "LOCAL STATUS", match: (r) => ["GARAGE","METNO","VPN","BAMBU","NAS","TESLA"].indexOf(r.origin) >= 0 }
  ];

  const rowsEl = document.getElementById("rows");
  const tickerText = document.getElementById("ticker-text");
  const updatedEl = document.getElementById("updated");
  const sourcesEl = document.getElementById("sources");
  const hhEl = document.getElementById("hh");
  const mmEl = document.getElementById("mm");
  const ssEl = document.getElementById("ss");
  const viewName = document.getElementById("view-name");
  const viewHint = document.getElementById("view-hint");
  const viewDots = document.getElementById("view-dots");
  const versionLine = document.getElementById("version-line");

  let firstRenderSent = false;
  let latest = { rows: [] };
  let viewIndex = 0;

  // ------------------------------------------------------------------ sound
  let audioCtx = null;
  let lastClickAt = 0;
  function flapClick() {
    try {
      if (!audioCtx) {
        const AC = window.AudioContext || window.webkitAudioContext;
        if (!AC) return;
        audioCtx = new AC();
      }
      if (audioCtx.state === "suspended") { audioCtx.resume(); }
      const now = performance.now();
      if (now - lastClickAt < SOUND_MIN_GAP_MS) return;
      lastClickAt = now;
      const t = audioCtx.currentTime;
      // short metallic tick: fast pitch drop + quick decay, like a plate release
      const o = audioCtx.createOscillator();
      const g = audioCtx.createGain();
      o.type = "square";
      o.frequency.setValueAtTime(1500 + Math.random() * 400, t);
      o.frequency.exponentialRampToValueAtTime(300, t + 0.03);
      g.gain.setValueAtTime(0.045, t);
      g.gain.exponentialRampToValueAtTime(0.0001, t + 0.035);
      o.connect(g);
      g.connect(audioCtx.destination);
      o.start(t);
      o.stop(t + 0.04);
    } catch (e) { /* audio is best-effort */ }
  }

  // ------------------------------------------------------------- flap engine
  // Each plate is tracked individually: current drum position, target, step
  // interval, next-due time. Plates fall one character at a time until they
  // reach the requested character — like a real rotary drum.
  const animFlaps = new Set();

  function makeFlap() {
    const f = document.createElement("span");
    f.className = "flap space";
    f.textContent = "";
    f._mech = { cur: 0, target: 0, interval: STEP_MAX_MS, nextAt: 0, active: false, color: null, onDone: null };
    return f;
  }

  function applyColor(f, colorClass) {
    f.classList.remove("stat-ok", "stat-warn", "stat-crit", "stat-info");
    if (colorClass) f.classList.add(colorClass);
  }

  function settle(f) {
    const m = f._mech;
    m.cur = m.target;
    m.active = false;
    animFlaps.delete(f);
    const ch = ALPHA[m.cur];
    f.textContent = ch === " " ? "" : ch;
    f.classList.toggle("space", ch === " ");
    f.classList.remove("flip");
    if (m.onDone) { const cb = m.onDone; m.onDone = null; cb(); }
  }

  function scheduleFlap(f, ch, colorClass, delayMs, onDone) {
    const m = f._mech;
    const t = idxOf(ch);
    m.onDone = onDone || null;
    if (colorClass !== m.color) { m.color = colorClass; applyColor(f, colorClass); }
    if (t === m.cur && !m.active) {
      if (m.onDone) { const cb = m.onDone; m.onDone = null; cb(); }
      return;
    }
    const dist = (t - m.cur + ALPHA.length) % ALPHA.length;
    m.target = t;
    if (dist === 0) { settle(f); return; }
    // Sweep duration scales with distance but never exceeds FULL_ROT_MS
    let interval = Math.min(STEP_MAX_MS, FULL_ROT_MS / dist);
    if (interval < STEP_MIN_MS) interval = STEP_MIN_MS;
    m.interval = interval;
    m.nextAt = performance.now() + delayMs;
    if (!m.active) {
      m.active = true;
      animFlaps.add(f);
    }
  }

  function stepFlap(f) {
    const m = f._mech;
    m.cur = (m.cur + 1) % ALPHA.length;
    const ch = ALPHA[m.cur];
    f.textContent = ch === " " ? "" : ch;
    f.classList.toggle("space", ch === " ");
    f.classList.remove("flip");
    void f.offsetWidth; // restart the CSS fall animation
    f.classList.add("flip");
    flapClick();
    if (m.cur === m.target) {
      settle(f);
    } else {
      m.nextAt = performance.now() + m.interval;
    }
  }

  function mechanicalTick() {
    if (animFlaps.size === 0) return;
    const now = performance.now();
    const due = [];
    animFlaps.forEach((f) => {
      if (now >= f._mech.nextAt) due.push(f);
    });
    for (let i = 0; i < due.length; i++) stepFlap(due[i]);
  }
  setInterval(mechanicalTick, TICK_MS);

  // ------------------------------------------------- row scheduler (max 2)
  const jobQueue = [];
  let activeJobs = 0;

  function pumpJobs() {
    while (activeJobs < MAX_ACTIVE_ROWS && jobQueue.length > 0) {
      const job = jobQueue.shift();
      activeJobs++;
      startJob(job);
    }
  }

  function startJob(job) {
    // Cancel any still-falling plates owned by this row (stale update)
    job.specs.forEach((spec, f) => {
      const m = f._mech;
      if (m.active) {
        m.active = false;
        animFlaps.delete(f);
        m.onDone = null;
      }
    });
    let pending = 0;
    let done = 0;
    const onPlate = () => {
      done++;
      if (done >= pending) {
        activeJobs--;
        pumpJobs();
      }
    };
    job.specs.forEach((spec, f) => {
      pending++;
      scheduleFlap(f, spec.ch, spec.color, spec.delay, onPlate);
    });
    if (pending === 0) { activeJobs--; pumpJobs(); }
  }

  // -------------------------------------------------------------- build DOM
  function makeFlaps(len, cls) {
    const wrap = document.createElement("div");
    wrap.className = "flaps " + (cls || "");
    for (let i = 0; i < len; i++) wrap.appendChild(makeFlap());
    return wrap;
  }

  const rowRefs = [];
  function buildRows() {
    rowsEl.innerHTML = "";
    rowRefs.length = 0;
    for (let i = 0; i < ROWS; i++) {
      const row = document.createElement("div");
      row.className = "row";
      const fFlight = makeFlaps(COLS.flight);
      const fOrigin = makeFlaps(COLS.origin);
      const fDest = makeFlaps(COLS.destination);
      const fNote = makeFlaps(COLS.note);
      const fStat = makeFlaps(COLS.status, "cell-stat");
      const fTime = makeFlaps(COLS.time, "cell-time");
      row.appendChild(fFlight);
      row.appendChild(fOrigin);
      row.appendChild(fDest);
      row.appendChild(fNote);
      row.appendChild(fStat);
      row.appendChild(fTime);
      rowsEl.appendChild(row);
      rowRefs.push({ row, fFlight, fOrigin, fDest, fNote, fStat, fTime, lastText: null });
    }
  }

  function statusClass(sev) {
    if (sev === "crit") return "stat-crit";
    if (sev === "warn") return "stat-warn";
    if (sev === "ok") return "stat-ok";
    return "stat-info";
  }

  function pad(s, n) {
    s = (s == null ? "" : String(s)).toUpperCase();
    if (s.length > n) s = s.slice(0, n);
    while (s.length < n) s += " ";
    return s;
  }

  function rowText(item) {
    return {
      flight: item.flight || "",
      origin: item.origin || "",
      destination: item.destination || "",
      note: item.note || "",
      status: item.status || "",
      time: item.time || ""
    };
  }

  function sameText(a, b) {
    return !!a && !!b &&
      a.flight === b.flight && a.origin === b.origin &&
      a.destination === b.destination && a.note === b.note &&
      a.status === b.status && a.time === b.time;
  }

  function collectSpecs(wrap, text, colorClass, specs) {
    const chars = pad(text, wrap.children.length).split("");
    for (let i = 0; i < wrap.children.length; i++) {
      const f = wrap.children[i];
      specs.set(f, { ch: chars[i], color: colorClass, delay: i * CHAR_STAGGER_MS });
    }
  }

  function setCellInstant(wrap, text, colorClass) {
    const chars = pad(text, wrap.children.length).split("");
    for (let i = 0; i < wrap.children.length; i++) {
      const f = wrap.children[i];
      const m = f._mech;
      m.active = false;
      animFlaps.delete(f);
      m.onDone = null;
      m.cur = idxOf(chars[i]);
      m.target = m.cur;
      const ch = ALPHA[m.cur];
      f.textContent = ch === " " ? "" : ch;
      f.classList.toggle("space", ch === " ");
      applyColor(f, colorClass);
      m.color = colorClass;
    }
  }

  // Paint one row: queue a mechanical job when anything changed, else repaint
  // instantly. Empty spaces run through the same drum as visible characters.
  function paintRow(i, item, animate) {
    const ref = rowRefs[i];
    const prev = ref.lastText;
    const t = rowText(item);
    if (sameText(prev, t)) return;
    ref.lastText = t;
    if (!animate) {
      setCellInstant(ref.fFlight, t.flight, null);
      setCellInstant(ref.fOrigin, t.origin, null);
      setCellInstant(ref.fDest, t.destination, null);
      setCellInstant(ref.fNote, t.note, null);
      setCellInstant(ref.fStat, t.status, statusClass(item.severity));
      setCellInstant(ref.fTime, t.time, null);
      return;
    }
    const specs = new Map();
    collectSpecs(ref.fFlight, t.flight, null, specs);
    collectSpecs(ref.fOrigin, t.origin, null, specs);
    collectSpecs(ref.fDest, t.destination, null, specs);
    collectSpecs(ref.fNote, t.note, null, specs);
    collectSpecs(ref.fStat, t.status, statusClass(item.severity), specs);
    collectSpecs(ref.fTime, t.time, null, specs);
    jobQueue.push({ specs: specs });
    pumpJobs();
  }

  function paintDots() {
    viewDots.innerHTML = "";
    VIEWS.forEach((v, i) => {
      const d = document.createElement("span");
      if (i === viewIndex) d.className = "on";
      viewDots.appendChild(d);
    });
  }

  function currentItems() {
    const view = VIEWS[viewIndex];
    const all = (latest && latest.rows) || [];
    const filtered = all.filter(view.match);
    if (filtered.length === 0 && all.length > 0) {
      return [{ flight: "----", origin: "BOARD", destination: view.name, note: "NO ROWS IN THIS VIEW", status: "EMPTY", severity: "info", time: "" }];
    }
    return filtered;
  }

  function renderBoard(animate) {
    const items = currentItems();
    const view = VIEWS[viewIndex];
    viewName.textContent = view.name;
    viewHint.textContent = view.hint + " · " + (VIEW_MS / 1000) + "s ROTATION";
    paintDots();
    if (latest && latest.ticker) tickerText.textContent = latest.ticker;
    if (latest && latest.updated_label) updatedEl.textContent = latest.updated_label;
    if (latest && latest.sources_label) sourcesEl.textContent = latest.sources_label;
    document.body.classList.toggle("offline", !!(latest && latest.offline));

    for (let i = 0; i < ROWS; i++) {
      const ref = rowRefs[i];
      const item = items[i];
      if (!item) {
        ref.row.className = "row";
        paintRow(i, { flight: "", origin: "", destination: "", note: "", status: "", severity: "info", time: "" }, animate);
        continue;
      }
      ref.row.className = "row sev-" + (item.severity || "info");
      paintRow(i, item, animate);
    }
    if (!firstRenderSent) {
      firstRenderSent = true;
      try {
        if (window.GarageBoardNative && window.GarageBoardNative.firstRender) {
          window.GarageBoardNative.firstRender();
        }
        fetch("/api/rendered?src=first", { cache: "no-store" });
      } catch (e) {}
    }
  }

  function fitStage() {
    const frame = document.querySelector(".frame");
    if (!frame) return;
    const s = Math.min(window.innerWidth / 3840, window.innerHeight / 2160);
    frame.style.transform = "scale(" + s + ")";
  }

  function tickClock() {
    const now = new Date();
    const parts = new Intl.DateTimeFormat("en-US", {
      timeZone: "America/Los_Angeles",
      hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false
    }).formatToParts(now);
    const get = t => (parts.find(p => p.type === t) || {}).value || "00";
    const stamp = get("hour") + get("minute") + get("second");
    if (stamp === tickClock.last) return;
    tickClock.last = stamp;
    hhEl.textContent = get("hour");
    mmEl.textContent = get("minute");
    ssEl.textContent = get("second");
  }

  async function refresh() {
    try {
      const res = await fetch("/api/board.json?ts=" + Date.now(), { cache: "no-store" });
      if (!res.ok) throw new Error("http " + res.status);
      latest = await res.json();
      renderBoard(true);
    } catch (e) {
      latest = {
        offline: true,
        ticker: "FEED UNAVAILABLE — RETRYING LAN 10.0.0.20:8878",
        updated_label: "NO DATA",
        sources_label: "SOURCES: ERROR",
        rows: []
      };
      renderBoard(true);
    }
  }

  function rotate() {
    viewIndex = (viewIndex + 1) % VIEWS.length;
    renderBoard(true);
  }

  window.addEventListener("resize", fitStage);
  fitStage();
  buildRows();
  paintDots();
  tickClock();
  setInterval(tickClock, 250);
  refresh();
  setInterval(refresh, 8000);
  setInterval(rotate, VIEW_MS);
})();
