// Заставка RAVIL: из пистолета падает капля, вспыхивает логотип, загорается надпись,
// датчик топлива «заправляется» до 100%, после чего заставка исчезает.
// Показывается один раз за запуск приложения; по нажатию пропускается.
(() => {
  const root = document.getElementById('ravilSplash');
  if (!root) return;

  const SHOWN_KEY = 'ravil_splash_shown';
  let alreadyShown = false;
  try { alreadyShown = sessionStorage.getItem(SHOWN_KEY) === '1'; } catch (e) {}
  if (alreadyShown) { root.remove(); return; }
  try { sessionStorage.setItem(SHOWN_KEY, '1'); } catch (e) {}

  const cv = document.getElementById('splashFx');
  const ctx = cv.getContext('2d');
  const icon = document.getElementById('splashIcon');
  const nozzle = document.getElementById('splashNozzle');
  const gFill = document.getElementById('splashGaugeFill');
  const needle = document.getElementById('splashNeedle');
  const pct = document.getElementById('splashPct');
  const ticks = document.getElementById('splashTicks');

  const GL = gFill.getTotalLength();
  gFill.style.strokeDasharray = GL;
  for (let i = 0; i <= 8; i++) {
    const a = Math.PI + (i / 8) * Math.PI, r1 = 60, r2 = i % 4 === 0 ? 50 : 54;
    const l = document.createElementNS('http://www.w3.org/2000/svg', 'line');
    l.setAttribute('class', 'splash-tick');
    l.setAttribute('x1', 100 + r1 * Math.cos(a)); l.setAttribute('y1', 100 + r1 * Math.sin(a));
    l.setAttribute('x2', 100 + r2 * Math.cos(a)); l.setAttribute('y2', 100 + r2 * Math.sin(a));
    ticks.appendChild(l);
  }

  // Время этапов в секундах
  const T = { form: .6, fall: 1.1, hit: 1.55, nozzleOut: 1.95, word: 2.1, gauge: 2.3, gaugeEnd: 4.1, idle: 3.7, done: 5.1 };
  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
  const easeOut = (t) => 1 - Math.pow(1 - t, 3);
  const easeInOut = (t) => (t < .5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2);

  let W = 0, H = 0;
  function resize() {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    W = window.innerWidth; H = window.innerHeight;
    cv.width = W * dpr; cv.height = H * dpr;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    placeNozzle();
  }
  // Точка, куда падает капля: верх капли на логотипе. Считаем по полному размеру,
  // а не по сжатому во время появления (масштаб идёт от центра).
  function tip() {
    const r = icon.getBoundingClientRect();
    const w = icon.offsetWidth, h = icon.offsetHeight;
    return { x: r.left + r.width / 2, y: r.top + r.height / 2 - h / 2 + h * .19, w };
  }
  function spout() {
    const r = nozzle.getBoundingClientRect();
    return { x: r.left + r.width * (12 / 130), y: r.top + r.height * (68 / 90) };
  }
  function placeNozzle() {
    const t = tip();
    const nw = nozzle.getBoundingClientRect().width || W * .3;
    nozzle.style.left = `${t.x - nw * (12 / 130)}px`;
    nozzle.style.top = `${Math.max(8, t.y - H * .16 - nw * (68 / 130))}px`;
  }

  let particles = [], rings = [], flash = 0, impacted = false;
  const motes = Array.from({ length: 30 }, () => mote(true));
  function mote(any) {
    return { x: Math.random(), y: any ? Math.random() : 1.05, r: Math.random() * 1.5 + .4,
      s: Math.random() * .03 + .015, a: Math.random() * .45 + .15, p: Math.random() * 6.28 };
  }
  function splash(x, y, k) {
    for (let i = 0; i < 34; i++) {
      const ang = -Math.PI / 2 + (Math.random() - .5) * Math.PI * 1.15;
      const sp = (Math.random() * 220 + 100) * k;
      particles.push({ x, y, vx: Math.cos(ang) * sp, vy: Math.sin(ang) * sp, r: Math.random() * 2.3 + .7,
        life: 1, decay: Math.random() * .8 + .7 });
    }
    rings.push({ x, y, r: 3, a: .9, v: 120 * k }, { x, y, r: 2, a: .7, v: 75 * k });
    flash = 1;
  }
  function droplet(x, y, s) {
    ctx.save();
    ctx.shadowColor = '#3d8bff'; ctx.shadowBlur = 18;
    const g = ctx.createLinearGradient(x, y - s * 1.7, x, y + s * 1.2);
    g.addColorStop(0, '#eef5ff'); g.addColorStop(1, '#3d8bff');
    ctx.fillStyle = g;
    ctx.beginPath(); ctx.moveTo(x, y - s * 1.7);
    ctx.bezierCurveTo(x + s * .2, y - s, x + s, y - s * .2, x + s, y + s * .2);
    ctx.arc(x, y + s * .2, s, 0, Math.PI);
    ctx.bezierCurveTo(x - s, y - s * .2, x - s * .2, y - s, x, y - s * 1.7);
    ctx.fill(); ctx.restore();
  }

  const stages = new Set();
  function stage(cls, on) {
    if (on && !stages.has(cls)) { stages.add(cls); root.classList.add(cls); }
  }

  let start = 0, last = 0, finished = false;
  function frame(now) {
    if (finished) return;
    const dt = Math.min((now - last) / 1000, .05); last = now;
    const t = (now - start) / 1000;
    ctx.clearRect(0, 0, W, H);

    ctx.fillStyle = '#7fb4ff';
    for (const m of motes) {
      m.y -= m.s * dt; m.p += dt * 2;
      if (m.y < -.05) Object.assign(m, mote(false));
      ctx.globalAlpha = m.a * (.6 + .4 * Math.sin(m.p));
      ctx.beginPath(); ctx.arc(m.x * W + Math.sin(m.p * .5) * 5, m.y * H, m.r, 0, 6.28); ctx.fill();
    }
    ctx.globalAlpha = 1;

    const tp = tip(), sp = spout(), k = clamp(tp.w / 120, .7, 1.5);
    if (t >= T.form && t < T.fall) {
      const p = (t - T.form) / (T.fall - T.form);
      droplet(sp.x, sp.y + 6 * k * p, 7 * k * easeOut(p));
    } else if (t >= T.fall && t < T.hit) {
      const p = (t - T.fall) / (T.hit - T.fall);
      droplet(tp.x, sp.y + 6 * k + (tp.y - sp.y - 6 * k) * p * p, 7 * k);
    } else if (t >= T.hit && !impacted) {
      impacted = true;
      splash(tp.x, tp.y, k);
    }

    if (flash > 0) {
      const g = ctx.createRadialGradient(tp.x, tp.y, 0, tp.x, tp.y, 180 * k);
      g.addColorStop(0, `rgba(200,225,255,${.5 * flash})`); g.addColorStop(1, 'rgba(61,139,255,0)');
      ctx.fillStyle = g; ctx.fillRect(0, 0, W, H);
      flash = Math.max(0, flash - dt * 2.8);
    }
    ctx.save(); ctx.strokeStyle = '#9cc4ff'; ctx.lineWidth = 1.5; ctx.shadowColor = '#3d8bff'; ctx.shadowBlur = 10;
    for (const r of rings) {
      r.r += r.v * dt; r.v *= 1 - dt * 1.2; r.a -= dt * .8;
      if (r.a <= 0) continue;
      ctx.globalAlpha = r.a; ctx.beginPath(); ctx.ellipse(r.x, r.y, r.r, r.r * .35, 0, 0, 6.28); ctx.stroke();
    }
    ctx.restore(); rings = rings.filter((r) => r.a > 0);

    ctx.save(); ctx.shadowColor = '#3d8bff'; ctx.shadowBlur = 8; ctx.fillStyle = '#cfe3ff';
    for (const p of particles) {
      p.vy += 640 * dt; p.x += p.vx * dt; p.y += p.vy * dt; p.life -= p.decay * dt;
      if (p.life <= 0) continue;
      ctx.globalAlpha = p.life; ctx.beginPath(); ctx.arc(p.x, p.y, p.r * p.life + .3, 0, 6.28); ctx.fill();
    }
    ctx.restore(); particles = particles.filter((p) => p.life > 0);

    const gp = easeInOut(clamp((t - T.gauge) / (T.gaugeEnd - T.gauge), 0, 1));
    gFill.style.strokeDashoffset = GL * (1 - gp);
    needle.setAttribute('transform', `rotate(${-90 + 180 * gp} 100 100)`);
    pct.textContent = `${Math.round(gp * 100)}%`;

    stage('s-nozzle', true);
    stage('s-nozzle-out', t >= T.nozzleOut);
    stage('s-icon', t >= T.hit);
    stage('s-word', t >= T.word);
    stage('s-gauge', t >= T.gauge);
    stage('s-idle', t >= T.idle);
    if (t >= T.done) { finish(); return; }

    requestAnimationFrame(frame);
  }

  function finish() {
    if (finished) return;
    finished = true;
    root.classList.add('s-hide');
    window.removeEventListener('resize', resize);
    setTimeout(() => root.remove(), 450);
  }

  root.addEventListener('click', finish);
  window.addEventListener('resize', resize);
  // Страховка: если кадры анимации не идут (вкладка в фоне, слабое устройство), заставка всё равно закроется
  setTimeout(finish, T.done * 1000 + 800);

  // Заставка всегда проигрывается полностью (как в ролике), даже при выключенных
  // эффектах анимации в системе: она короткая и пропускается нажатием.
  resize();
  start = performance.now() + 150;
  last = performance.now();
  requestAnimationFrame(frame);
})();
