// ✏️ 차트 탭 (사용자 요청 26.12.17 "지표 탭 한눈에 보기의 지표를 차트 탭에 다 넣어서 그 차트로 볼 수 있게")
// 화면 구성: user: 사용자의 보유·관심 종목 사이트 '✏️ 내 차트'(사용자가 트레이딩뷰를 본떠 만든 차트, draw.js)를 참고해 우리 자료(선 그래프)로 다시 그림
// 지표 목록·자료 = index.html indGroups() (📊 지표 탭과 같은 목록·같은 자료) · index.html 의 DATA, css, fmtNum, showTab 을 씀
// 그은 선은 이 기기 브라우저에만 저장 (localStorage "tv:지표") — 점이 [날 번호, 값]이라 일·주·월 어디서나 같은 자리
const TV = {k: '', key: '', nm: '', s: null, f: null, step: false, dec: 2, tf: 'd', B: null, end: 0, bw: 4, fix: null, pr: [0, 1],
  dr: [], hist: [], snap: '[]', tool: '', sel: -1, pend: null, cross: null, raf: 0, arm: false, init: false, head: '', refit: true, L: []};
const TVG = {W: 0, H: 0, pw: 0, ph: 0, ax: 56, bx: 22};
const TV_TF = [['d', '일'], ['w', '주'], ['m', '월']];
const TV_TOOL = [['t', '추세선', '차트를 두 번 누르거나 끌어서 긋기'], ['r', '범위 %', '두 점을 누르면 사이가 몇 % 인지'], ['h', '가로줄', '한 번 누르면 그 값에 줄'],
  ['f', '반값', '오른(내린) 구간의 시작과 끝을 누르면 딱 절반 값에 줄']];
const TV_ICON = {  // draw.js 와 같은 그림
  t: '<path d="M8 20L20 8"/><circle cx="6.5" cy="21.5" r="2"/><circle cx="21.5" cy="6.5" r="2"/>',
  r: '<path d="M5 6h14M9 22h14M14 22V9M11 12l3-3 3 3"/><circle cx="21" cy="6" r="2"/><circle cx="7" cy="22" r="2"/>',
  h: '<path d="M3 14h8M17 14h8"/><circle cx="14" cy="14" r="2.5"/>',
  f: '<path d="M4 5h20M4 23h20"/><path d="M4 14h20" stroke-dasharray="4 3" stroke-width="2.4"/><path d="M8 8v3M8 17v3" stroke-width="1"/>'};
const TV_BLUE = '#2962ff';
const tvGet = (k, d) => { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch (e) { return d; } };
const tvPut = (k, v) => { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) { /* 사생활 보호 창이면 화면에만 */ } };
const tvCl = (v, a, b) => Math.max(a, Math.min(b, v));
// 날짜 ↔ 날 번호 (1970-01-01 = 0) · 'YYYY-MM'(월별 자료)은 그달 1일
const tvDay = t => Date.UTC(+t.slice(0, 4), +t.slice(5, 7) - 1, +t.slice(8, 10) || 1) / 864e5;
const tvYmd = d => { const x = new Date(d * 864e5); return [x.getUTCFullYear(), x.getUTCMonth(), x.getUTCDate(), x.getUTCDay()]; };
const tvFri = d => d + 5 - ((d + 4) % 7);  // 그 주 금요일
const tvMonEnd = (d, add = 0) => { const [y, m] = tvYmd(d); return Date.UTC(y, m + 1 + add, 0) / 864e5; };
const tvDate = (d, tf) => { const [y, m, dd, w] = tvYmd(d); return tf === 'm' ? `${y}년 ${m + 1}월` : `${y}-${String(m + 1).padStart(2, '0')}-${String(dd).padStart(2, '0')} (${'일월화수목금토'[w]})${tf === 'w' ? ' 주' : ''}`; };

// 점 = 그 기간 마지막 값 (주 = 금요일 · 월 = 말일로 묶음) + 오른쪽 미래 빈칸 (자료 간격대로 — 매일 자료는 주말만 건너뜀, 공휴일은 모름)
function tvBars(s, tf, cs) {
  const T = [], C = [];
  s.x.forEach((x, i) => { const d = tvDay(x), k = tf === 'w' ? tvFri(d) : tf === 'm' ? tvMonEnd(d) : d, v = s.y[i] * cs;
    if (T.length && T[T.length - 1] === k) C[C.length - 1] = v; else { T.push(k); C.push(v); } });
  const N = T.length, gs = T.slice(-31).map((t, i, a) => t - a[i - 1]).slice(1).sort((a, b) => a - b), gap = gs[gs.length >> 1] || 1;
  let d = T[N - 1];
  for (let k = {d: 260, w: 156, m: 60}[tf]; k > 0; k--) {
    if (gap >= 25) d = tvMonEnd(d, 1); else if (gap <= 3) do d++; while ([0, 6].includes((d + 4) % 7)); else d += gap;
    T.push(d);
  }
  return {T, C, N, tf, bpm: N / Math.max(1, (T[N - 1] - T[0]) / 30.44), hi: Math.max(...C), lo: Math.min(...C)};
}
console.assert((() => { const s = {x: ['2026-12-01', '2026-12-02', '2026-12-08', '2027-01-04'], y: [1, 2, 3, 4]}, w = tvBars(s, 'w', 1), m = tvBars(s, 'm', 10);
  return w.N === 3 && w.C.join() === '2,3,4' && tvYmd(w.T[0])[3] === 5 && m.N === 2 && m.C.join() === '30,40' && tvDay('2026-03') === tvDay('2026-03-01'); })(), 'tvBars');

const tvX = i => TVG.pw - (TV.end - i) * TV.bw, tvI = x => TV.end - (TVG.pw - x) / TV.bw;
const tvY = p => (TV.pr[1] - p) / (TV.pr[1] - TV.pr[0]) * TVG.ph, tvP = y => TV.pr[1] - y / TVG.ph * (TV.pr[1] - TV.pr[0]);
const tvIdx = day => { const T = TV.B.T; let a = 0, z = T.length - 1; while (a < z) { const m = (a + z) >> 1; if (T[m] < day) a = m + 1; else z = m; } return a; };  // 그 날짜가 들어 있는 점
const tvF = v => fmtNum(v, TV.dec);
const tvRound = p => +p.toFixed(TV.dec);
// 화면 자리 → {i: 점 번호(미래 칸 포함), p: 값}. 약한 자석: 그 점 값이 12px 안이면 거기에 붙음
function tvPos(x, y, magnet = true) {
  const b = TV.B, i = tvCl(Math.round(tvI(x)), 0, b.T.length - 1);
  return magnet && i < b.N && Math.abs(tvY(b.C[i]) - y) < 12 ? {i, p: b.C[i]} : {i, p: tvRound(tvP(y))};
}
const tvPt = pos => [TV.B.T[pos.i], pos.p];
const tvPx = pt => [tvX(tvIdx(pt[0])), tvY(pt[1])];
// 저장할 때마다 바로 앞 모습을 쌓아 둠 → '↶ 이전' (화면을 열어 둔 동안만)
const tvSave = () => { const s = JSON.stringify(TV.dr); if (s !== TV.snap) { TV.hist.push(TV.snap); if (TV.hist.length > 50) TV.hist.shift(); TV.snap = s; } tvPut(TV.key, TV.dr); };
function tvUndo() { if (!TV.hist.length) return; TV.snap = TV.hist.pop(); TV.dr = JSON.parse(TV.snap); TV.sel = -1; TV.pend = null; tvPut(TV.key, TV.dr); }
const tvAsk = () => { if (!TV.raf) TV.raf = requestAnimationFrame(tvRender); };
function tvFit() {  // 처음 화면: 최근 점들(일 1년 · 주 3년 · 월 10년쯤) + 오른쪽 14% 는 미래 빈칸
  const b = TV.B, k = Math.min(b.N, {d: 250, w: 156, m: 120}[b.tf]);
  TV.bw = tvCl(TVG.pw * 0.84 / k, 0.05, 40); TV.end = b.N - 1 + TVG.pw * 0.14 / TV.bw; TV.fix = null;
}
function tvLim() { TV.end = tvCl(TV.end, 3, TV.B.T.length + 1); }
function tvZoom(f, x) { const i = tvI(x); TV.bw = tvCl(TV.bw * f, 0.05, 60); TV.end = i + (TVG.pw - x) / TV.bw; tvLim(); }
function tvSize() {
  const cv = document.getElementById('tvCv'), r = cv.getBoundingClientRect();
  if (!TV.B || !r.width) return;
  const dpr = window.devicePixelRatio || 1, first = !TVG.W || TV.refit;
  TVG.W = r.width; TVG.H = r.height; cv.width = Math.round(r.width * dpr); cv.height = Math.round(r.height * dpr);
  const c = cv.getContext('2d'); c.font = '12px system-ui, sans-serif';
  TVG.ax = Math.ceil(Math.max(c.measureText(tvF(TV.B.hi)).width, c.measureText(tvF(TV.B.lo)).width)) + 14;
  TVG.pw = TVG.W - TVG.ax; TVG.ph = TVG.H - TVG.bx;
  if (first) { tvFit(); TV.refit = false; }  // 폭만 바뀌면 오른쪽 끝 점은 그대로
  tvAsk();
}

function tvRender() {
  TV.raf = 0;
  const b = TV.B, cv = document.getElementById('tvCv');
  if (!b || !TVG.W || !cv.getClientRects().length) return;
  const c = cv.getContext('2d'), {W, pw, ph} = TVG, H = TVG.H, dpr = window.devicePixelRatio || 1;
  const K = {bg: css('--surface'), ink: css('--ink'), ink2: css('--ink2'), grid: css('--line'), up: css('--bad'), dn: css('--g1'), mut: css('--muted')};
  c.setTransform(dpr, 0, 0, dpr, 0, 0);
  c.fillStyle = K.bg; c.fillRect(0, 0, W, H);
  c.font = '12px system-ui, sans-serif'; c.textBaseline = 'middle';
  // 값 눈금: 보이는 점의 최고~최저 + 위아래 10% · 눈금을 손으로 늘였으면 그대로 (fix)
  const i0 = Math.max(0, Math.ceil(tvI(0))), i1 = Math.min(b.N - 1, Math.floor(tvI(pw)));
  let lo = Infinity, hi = -Infinity;
  for (let i = i0; i <= i1; i++) { lo = Math.min(lo, b.C[i]); hi = Math.max(hi, b.C[i]); }
  if (!(hi > lo)) { const p = b.C[tvCl(i1, 0, b.N - 1)], e = Math.abs(p) * 0.05 || 1; lo = p - e; hi = p + e; }
  TV.pr = TV.fix || [lo - (hi - lo) * 0.1, hi + (hi - lo) * 0.1];
  const line = (x1, y1, x2, y2) => { c.beginPath(); c.moveTo(x1, y1); c.lineTo(x2, y2); c.stroke(); };
  const tag = (y, t, bg, fg = '#fff') => { c.fillStyle = bg; c.fillRect(pw, y - 10, W - pw, 20); c.fillStyle = fg; c.textAlign = 'left'; c.fillText(t, pw + 5, y + 0.5); };
  const nice = x => { const e = 10 ** Math.floor(Math.log10(x)), f = x / e; return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * e; };
  const st = nice((TV.pr[1] - TV.pr[0]) / Math.max(2, ph / 46)), td = Math.min(4, (String(+st.toPrecision(3)).split('.')[1] || '').length);
  c.strokeStyle = K.grid; c.lineWidth = 1; c.setLineDash([1, 3]); c.fillStyle = K.ink2; c.textAlign = 'left';
  for (let k = Math.ceil(TV.pr[0] / st); k * st <= TV.pr[1]; k++) { const y = Math.round(tvY(k * st)) + 0.5; line(0, y, pw, y); c.fillText(fmtNum(k * st, td), pw + 5, y); }
  // 날짜 눈금: 한 칸이 64px 넘게 되는 달 간격 (1·2·3·6달 · 1·2·5·10년), 1월은 굵게 연도
  const ym = i => { const [y, m] = tvYmd(b.T[i]); return y * 12 + m; };
  const ppm = TV.bw * b.bpm, ms = [1, 2, 3, 6, 12, 24, 60, 120].find(k => ppm * k >= 64) || 120;
  c.textAlign = 'center';
  for (let i = Math.max(1, Math.floor(tvI(0))); i <= Math.min(b.T.length - 1, Math.ceil(tvI(pw))); i++) {
    const k = ym(i); if (k === ym(i - 1) || k % ms) continue;
    const x = Math.round(tvX(i)) + 0.5, yr = k % 12 === 0;
    c.strokeStyle = K.grid; line(x, 0, x, ph);
    c.font = `${yr ? '700 ' : ''}12px system-ui, sans-serif`; c.fillStyle = yr ? K.ink : K.ink2; c.fillText(yr ? k / 12 : `${k % 12 + 1}월`, x, ph + TVG.bx / 2);
  }
  c.font = '12px system-ui, sans-serif'; c.setLineDash([]);
  c.save(); c.beginPath(); c.rect(0, 0, pw, ph); c.clip();
  // 지표 선 (기준금리처럼 계단인 자료는 계단으로) · 점 사이가 넓으면(드문 자료·확대) 점도 찍음
  const a = Math.max(0, i0 - 1), z = Math.min(b.N - 1, i1 + 1);
  c.strokeStyle = K.ink; c.lineWidth = 1.6; c.lineJoin = 'round'; c.beginPath();
  for (let i = a; i <= z; i++) { const x = tvX(i), y = tvY(b.C[i]); if (i === a) c.moveTo(x, y); else { if (TV.step) c.lineTo(x, tvY(b.C[i - 1])); c.lineTo(x, y); } }
  c.stroke();
  if (TV.bw >= 6) { c.fillStyle = K.ink; for (let i = a; i <= z; i++) { c.beginPath(); c.arc(tvX(i), tvY(b.C[i]), 2, 0, 7); c.fill(); } }
  // '최고' = 받은 자료 전체에서 가장 높은 값(화면에 보일 때만) · 보이는 구간 가장 낮은 값 (draw.js 처럼)
  if (i1 > i0) {
    const mark = (i, v, t) => { const x = tvX(i), y = tvY(v), left = x + 10 + c.measureText(t).width > pw; c.strokeStyle = c.fillStyle = K.ink2; c.lineWidth = 1; line(x, y, x + (left ? -8 : 8), y); c.textAlign = left ? 'right' : 'left'; c.fillText(t, x + (left ? -10 : 10), y); };
    let hI = 0, lI = i0;
    for (let i = 0; i < b.N; i++) if (b.C[i] > b.C[hI]) hI = i;
    for (let i = i0; i <= i1; i++) if (b.C[i] < b.C[lI]) lI = i;
    if (hI >= i0 && hI <= i1) mark(hI, b.C[hI], '최고 ' + tvF(b.C[hI]));
    if (lI !== hI) mark(lI, b.C[lI], tvF(b.C[lI]));
  }
  // 지금 값: 점선 (앞 점보다 오르면 빨강 · 내리면 파랑 — 사이트 다른 차트와 같게)
  const last = b.C[b.N - 1], prev = b.N > 1 ? b.C[b.N - 2] : last, nowCol = last >= prev ? K.up : K.dn, yl = Math.round(tvY(last)) + 0.5;
  c.strokeStyle = nowCol; c.setLineDash([2, 3]); line(0, yl, pw, yl); c.setLineDash([]);
  // 내가 그은 선 (draw.js 와 같은 모양)
  const tags = [];
  const dot = (x, y, cl) => { c.beginPath(); c.arc(x, y, 5, 0, 7); c.fillStyle = K.bg; c.fill(); c.strokeStyle = cl; c.lineWidth = 2; c.stroke(); };
  const sg = v => v > 0 ? '+' : v < 0 ? '−' : '';
  const shape = (d, sel) => {
    const cl = d.c || TV_BLUE, [xa, ya] = tvPx(d.a), [xb, yb] = d.b ? tvPx(d.b) : [xa, ya];
    c.strokeStyle = cl; c.lineWidth = d.w || 1;
    if (d.k === 'h') { line(0, Math.round(ya) + 0.5, pw, Math.round(ya) + 0.5); tags.push([ya, tvF(d.a[1]), cl]); if (sel) dot(pw - 46, ya, cl); return; }
    if (d.k === 't') { line(xa, ya, xb, yb); if (sel) { dot(xa, ya, cl); dot(xb, yb, cl); } return; }
    if (d.k === 'f') {  // 반값(50%): 구간 두 끝 값에 가는 줄 + 딱 절반 값에 굵은 점선, 오른쪽 끝까지
      const x0 = Math.min(xa, xb), mid = (d.a[1] + d.b[1]) / 2, ymid = tvY(mid);
      c.globalAlpha = 0.06; c.fillStyle = cl; c.fillRect(x0, Math.min(ya, yb), pw - x0, Math.abs(yb - ya)); c.globalAlpha = 1;
      c.lineWidth = 1; line(x0, ya, pw, ya); line(x0, yb, pw, yb);
      c.lineWidth = 2; c.setLineDash([6, 4]); line(x0, ymid, pw, ymid); c.setLineDash([]);
      c.fillStyle = cl; c.textAlign = 'left'; c.font = 'bold 13px system-ui, sans-serif'; c.fillText(`50% 반값 ${tvF(mid)}`, x0 + 6, ymid - 9);
      c.font = '12px system-ui, sans-serif'; c.fillText(`시작 ${tvF(d.a[1])}`, x0 + 6, ya + (ya > yb ? -8 : 12)); c.fillText(`끝 ${tvF(d.b[1])}`, x0 + 6, yb + (yb > ya ? -8 : 12));
      tags.push([ymid, tvF(mid), cl]);
      if (sel) { dot(xa, ya, cl); dot(xb, yb, cl); }
      return;
    }
    // 범위 %: 두 값에 짧은 가로줄 + 가운데 화살표 + '차이 (몇 %)' 꼬리표 (시작 값이 0 이하면 % 는 안 씀)
    const xm = (xa + xb) / 2, dir = yb < ya ? -1 : 1, dp = d.b[1] - d.a[1];
    c.globalAlpha = 0.08; c.fillStyle = cl; c.fillRect(Math.min(xa, xb), Math.min(ya, yb), Math.abs(xb - xa), Math.abs(yb - ya)); c.globalAlpha = 1;
    line(Math.min(xa, xb) - 8, ya, Math.max(xa, xb) + 8, ya); line(Math.min(xa, xb) - 8, yb, Math.max(xa, xb) + 8, yb); line(xm, ya, xm, yb);
    if (Math.abs(yb - ya) > 8) { c.beginPath(); c.moveTo(xm - 6, yb - dir * 8); c.lineTo(xm, yb); c.lineTo(xm + 6, yb - dir * 8); c.stroke(); }
    const t = `${sg(dp)}${tvF(Math.abs(dp))}${d.a[1] > 0 ? ` (${sg(dp)}${fmtNum(Math.abs(dp / d.a[1]) * 100, 2)}%)` : ''}`;
    c.font = '13px system-ui, sans-serif'; const tw = c.measureText(t).width + 16, tx = tvCl(xm - tw / 2, 2, pw - tw - 2), ty = tvCl(yb + dir * 20, 14, ph - 14);
    c.fillStyle = K.bg; c.strokeStyle = K.grid; c.lineWidth = 1; c.beginPath(); if (c.roundRect) c.roundRect(tx, ty - 12, tw, 24, 6); else c.rect(tx, ty - 12, tw, 24); c.fill(); c.stroke();
    c.fillStyle = K.ink; c.textAlign = 'center'; c.fillText(t, tx + tw / 2, ty + 0.5); c.font = '12px system-ui, sans-serif';
    if (sel) { dot(xa, ya, cl); dot(xb, yb, cl); }
  };
  TV.dr.forEach((d, k) => shape(d, k === TV.sel));
  if (TV.pend) { const pa = tvPt(TV.pend.a); if (TV.pend.b) shape({k: TV.tool, a: pa, b: tvPt(TV.pend.b)}, true); else dot(...tvPx(pa), TV_BLUE); }
  c.restore();
  tags.forEach(([y, t, cl]) => { if (y > 8 && y < ph - 8) tag(y, t, cl); });
  if (yl > 0 && yl < ph) tag(yl, tvF(last), nowCol);
  // 십자선: 점선 + 아래 날짜 꼬리표 + 오른쪽 값 꼬리표 (미래 칸도 날짜가 나옴)
  const X = TV.cross;
  if (X) {
    const x = Math.round(tvX(X.i)) + 0.5, y = Math.round(tvY(X.p)) + 0.5;
    c.strokeStyle = K.mut; c.lineWidth = 1; c.setLineDash([4, 4]);
    if (x > 0 && x < pw) line(x, 0, x, ph);
    if (y > 0 && y < ph) line(0, y, pw, y);
    c.setLineDash([]);
    if (y > 0 && y < ph) tag(y, tvF(X.p), K.ink2, K.bg);
    if (x > 0 && x < pw) { const t = tvDate(b.T[X.i], b.tf), tw = c.measureText(t).width + 14, tx = tvCl(x - tw / 2, 0, W - tw);
      c.fillStyle = K.ink2; c.fillRect(tx, ph + 1, tw, TVG.bx - 2); c.fillStyle = K.bg; c.textAlign = 'center'; c.fillText(t, tx + tw / 2, ph + TVG.bx / 2); }
  }
  // 왼쪽 위 글: 이름 · 점 종류 / 지금 값 · 앞 점 대비 / 십자선이 자료 위면 그 날짜 값
  const f = TV.f, raw = v => v / f.cs, i = X && X.i < b.N ? X.i : -1;
  const head = `<b>${TV.nm}</b> · 1${{d: '일', w: '주', m: '달'}[b.tf]}<br><span style="color:${nowCol}">${f.val(raw(last))}${b.N > 1 ? ` <span class="small">${f.chg(raw(last), raw(prev))}</span>` : ''}</span>`
    + (i >= 0 ? `<br><span class="small">${tvDate(b.T[i], b.tf)}</span> <b>${f.val(raw(b.C[i]))}</b>` : '')
    + (TV.tool ? `<br><b style="color:${TV_BLUE}">✏️ ${TV_TOOL.find(a => a[0] === TV.tool)[2]}</b>` : '');  // 도구 안내는 여기 (차트 위에 줄이 생기면 차트가 밀림)
  if (head !== TV.head) document.getElementById('tvHead').innerHTML = TV.head = head;
}

// 누른 자리에 있는 내 선 (위에 그린 것부터) · 고른 선의 손잡이: 'a'·'b' = 끝점, 'm' = 몸통
const tvSegD = (x, y, x1, y1, x2, y2) => { const dx = x2 - x1, dy = y2 - y1, t = tvCl(((x - x1) * dx + (y - y1) * dy) / (dx * dx + dy * dy || 1), 0, 1); return Math.hypot(x - x1 - t * dx, y - y1 - t * dy); };
function tvHit(d, x, y) {
  const [xa, ya] = tvPx(d.a), [xb, yb] = d.b ? tvPx(d.b) : [xa, ya];
  if (d.k === 'h') return Math.abs(y - ya) <= 12 ? 'm' : null;
  if (Math.hypot(x - xa, y - ya) <= 16) return 'a';
  if (Math.hypot(x - xb, y - yb) <= 16) return 'b';
  if (d.k === 't') return tvSegD(x, y, xa, ya, xb, yb) <= 12 ? 'm' : null;
  if (d.k === 'f') return x >= Math.min(xa, xb) - 12 && [ya, yb, tvY((d.a[1] + d.b[1]) / 2)].some(v => Math.abs(y - v) <= 12) ? 'm' : null;
  return x >= Math.min(xa, xb) - 12 && x <= Math.max(xa, xb) + 12 && y >= Math.min(ya, yb) - 12 && y <= Math.max(ya, yb) + 12 ? 'm' : null;
}
const tvFind = (x, y) => { for (let k = TV.dr.length - 1; k >= 0; k--) if (tvHit(TV.dr[k], x, y)) return k; return -1; };
function tvAdd(d) { TV.dr.push(d); TV.sel = -1; TV.tool = ''; TV.pend = null; tvSave(); tvUi(); }

function tvUi() {
  document.getElementById('tvTools').innerHTML = TV_TOOL.map(([k, l, t]) => `<button data-tool="${k}" class="${TV.tool === k ? 'on' : ''}" title="${t}"><svg viewBox="0 0 28 28" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true">${TV_ICON[k]}</svg>${l}</button>`).join('');
  const full = document.getElementById('tvBox').classList.contains('full');
  document.getElementById('tvBtns').innerHTML = TV_TF.map(([k, l]) => `<button data-tf="${k}" class="${k === TV.tf ? 'on' : ''}">${l}</button>`).join('')
    + (TV.sel >= 0 ? '<button data-del="1">🗑 이 선 지우기</button>' : '') + (TV.hist.length ? '<button data-undo="1">↶ 이전</button>' : '')
    + (TV.fix ? '<button data-auto="1">↕ 눈금 자동</button>' : '') + '<button data-fit="1">↺ 처음 화면</button>'
    + (TV.dr.length ? `<button data-all="1">${TV.arm ? '한 번 더 누르면 전부 지움' : '🗑 선 전부'}</button>` : '')
    + `<button data-full="1">${full ? '✕ 전체 화면 끄기' : '⤢ 전체 화면'}</button>`;
  tvAsk();
}

// 📊 지표 탭과 같은 목록 (자료 없는 칸은 뺌)
function tvList() {
  const L = [];
  indGroups().forEach(([g, items]) => items.forEach(([k, nm, desc, s, dir, f, o = {}]) => { if (s) L.push({g, k, nm, desc, s, dir, f, step: !!o.step}); }));
  return L;
}
function tvOpen(k) {
  if (!DATA) return;
  if (!TV.init) tvInit();
  const L = TV.L = tvList(), it = L.find(o => o.k === (k || TV.k || tvGet('tv:last', ''))) || L[0];
  if (!it) return;
  let g = '';
  document.getElementById('tvSel').innerHTML = L.map(o => (o.g !== g ? `${g ? '</optgroup>' : ''}<optgroup label="${(g = o.g).replace(/"/g, '')}">` : '') + `<option value="${o.k}">${o.nm}</option>`).join('') + '</optgroup>';
  document.getElementById('tvSel').value = it.k;
  if (it.k === TV.k && TV.B) return tvSize();
  Object.assign(TV, {k: it.k, nm: it.nm, s: it.s, f: it.f, step: it.step, dec: +((/\.(\d)f/.exec(it.f.hf) || [0, 2])[1]),
    key: 'tv:' + (/^cds\d/.test(it.k) ? 'cds-' + it.nm : it.k)});  // CDS 칸은 그때그때 높은 두 곳이라 회사 이름으로 저장
  TV.dr = tvGet(TV.key, []) || []; TV.hist = []; TV.snap = JSON.stringify(TV.dr); TV.sel = -1; TV.pend = null; TV.cross = null; TV.tool = ''; TV.head = '';
  tvPut('tv:last', it.k);
  const s = it.s, n = s.x.length - 1;
  document.getElementById('tvDesc').innerHTML = `${it.desc} · 마지막 <b>${s.x[n]}</b> · 자료 ${s.x[0].slice(0, 7).replace('-', '.')}~ (${fmtNum(n + 1)}개)${it.dir ? ` · ${it.dir === 'hi' ? '높을수록' : '낮을수록'} 위험 신호` : ''}`;
  tvTf(TV.tf);
}
function tvTf(tf) { TV.tf = tf; tvPut('tv:tf', tf); TV.B = tvBars(TV.s, tf, TV.f.cs); TV.cross = null; TV.pend = null; TV.refit = true; TV.head = ''; tvUi(); tvSize(); }
function tvGo(k) { tvPut('tv:last', k); TV.k = ''; showTab('tv'); requestAnimationFrame(() => document.getElementById('sec-tv').scrollIntoView({block: 'start'})); }  // 📊 지표 탭 칸의 ✏️
function tvFull(on) { document.getElementById('tvBox').classList.toggle('full', on); document.body.style.overflow = on ? 'hidden' : ''; tvUi(); }

function tvInit() {
  TV.init = true;
  TV.tf = TV_TF.some(([k]) => k === tvGet('tv:tf', '')) ? tvGet('tv:tf', 'd') : 'd';
  const cv = document.getElementById('tvCv'), PT = new Map();
  let g0 = null, pz = null, tapAt = 0;
  new ResizeObserver(tvSize).observe(cv.parentElement);
  const at = e => { const r = cv.getBoundingClientRect(); return {x: e.clientX - r.left, y: e.clientY - r.top}; };
  cv.addEventListener('pointerdown', e => {
    if (!TV.B) return;
    try { cv.setPointerCapture(e.pointerId); } catch (_) { /* 점검용 가짜 누름은 못 잡음 */ }
    const p = at(e); PT.set(e.pointerId, p);
    if (PT.size === 2) { const [a, b] = [...PT.values()]; pz = {d: Math.hypot(a.x - b.x, a.y - b.y) || 1, bw: TV.bw, i: tvI((a.x + b.x) / 2)}; g0 = null; if (TV.pend && TV.pend.fresh) TV.pend = null; return; }
    const sel = TV.dr[TV.sel];
    let mode = 'pan', hit = null;
    if (p.x > TVG.pw) mode = 'axis';
    else if (p.y > TVG.ph) mode = 'pan';
    else if (TV.tool && 'trf'.includes(TV.tool)) { mode = 'draw'; if (!TV.pend) TV.pend = {a: tvPos(p.x, p.y), fresh: true}; }
    else if (TV.tool === 'h') mode = 'tap';
    else if (sel && (hit = tvHit(sel, p.x, p.y))) mode = 'edit';
    g0 = {...p, mode, hit, end: TV.end, fix: [...(TV.fix || TV.pr)], moved: false, orig: sel && JSON.parse(JSON.stringify(sel)), pos: tvPos(p.x, p.y, false)};
    tvAsk();
  });
  cv.addEventListener('pointermove', e => {
    if (!TV.B) return;
    const p = at(e);
    if (PT.has(e.pointerId)) PT.set(e.pointerId, p);
    if (pz && PT.size === 2) {  // 두 손가락: 벌리면 커짐
      const [a, b] = [...PT.values()], mx = (a.x + b.x) / 2;
      TV.bw = tvCl(pz.bw * Math.hypot(a.x - b.x, a.y - b.y) / pz.d, 0.05, 60); TV.end = pz.i + (TVG.pw - mx) / TV.bw; tvLim(); return tvAsk();
    }
    if (!g0) {  // 마우스를 그냥 움직일 때: 십자선 · 긋는 중이면 미리 보기
      if (e.pointerType !== 'mouse' || PT.size) return;
      if (TV.pend) TV.pend.b = tvPos(p.x, p.y); else TV.cross = p.x < TVG.pw && p.y < TVG.ph ? tvPos(p.x, p.y, false) : null;
      return tvAsk();
    }
    const dx = p.x - g0.x, dy = p.y - g0.y;
    if (!g0.moved && Math.hypot(dx, dy) < 8) return;
    if (!g0.moved && g0.mode === 'axis' && !TV.fix) setTimeout(tvUi, 0);  // '↕ 눈금 자동' 단추가 나오게
    g0.moved = true;
    if (g0.mode === 'axis') { const f = Math.exp(dy * 0.006), m = (g0.fix[0] + g0.fix[1]) / 2, h = (g0.fix[1] - g0.fix[0]) / 2 * f; TV.fix = [m - h, m + h]; }
    else if (g0.mode === 'pan') { TV.end = g0.end - dx / TV.bw; tvLim(); if (TV.fix) { const s = dy / TVG.ph * (g0.fix[1] - g0.fix[0]); TV.fix = [g0.fix[0] + s, g0.fix[1] + s]; } }
    else if (g0.mode === 'draw') TV.pend.b = tvPos(p.x, p.y);
    else if (g0.mode === 'edit') {
      const d = TV.dr[TV.sel], o = g0.orig, T = TV.B.T;
      if (g0.hit === 'm') { const q = tvPos(p.x, p.y, false), di = q.i - g0.pos.i, dp = tvP(p.y) - tvP(g0.y);
        for (const k of ['a', 'b']) if (o[k]) d[k] = [T[tvCl(tvIdx(o[k][0]) + di, 0, T.length - 1)], tvRound(o[k][1] + dp)];
        if (d.k === 'h') d.a[1] = tvPos(p.x, p.y).p; }
      else d[g0.hit] = tvPt(tvPos(p.x, p.y));
    }
    tvAsk();
  });
  const up = e => {
    const p = at(e); PT.delete(e.pointerId);
    if (pz) { if (PT.size < 2) pz = null; g0 = null; return; }
    const g = g0; g0 = null;
    if (!g || !TV.B) return;
    if (g.mode === 'draw') {
      const q = tvPos(p.x, p.y), a = TV.pend.a;
      if (!g.moved && TV.pend.fresh) { TV.pend.fresh = false; return tvAsk(); }  // 첫 점만 찍음 → 두 번째 누름을 기다림
      if (q.i === a.i && q.p === a.p) return tvAsk();
      return tvAdd({k: TV.tool, a: tvPt(a), b: tvPt(q)});
    }
    if (g.moved) { if (g.mode === 'edit') { tvSave(); tvUi(); } return tvAsk(); }
    if (g.mode === 'axis') { const now = Date.now(); if (now - tapAt < 400) TV.fix = null; tapAt = now; TV.cross = null; return tvUi(); }  // 눈금을 두 번 누르면 자동
    if (p.y > TVG.ph) { if (TV.cross) { TV.cross = null; tvAsk(); } return; }
    if (g.mode === 'tap') return tvAdd({k: 'h', a: tvPt(tvPos(p.x, p.y))});
    const k = tvFind(p.x, p.y);
    if (k >= 0) { TV.sel = k; TV.cross = null; }
    else { const q = tvPos(p.x, p.y, false), X = TV.cross; TV.sel = -1; TV.cross = X && Math.hypot(tvX(X.i) - p.x, tvY(X.p) - p.y) < 14 ? null : q; }  // 십자선 자리를 다시 누르면 숨김
    tvUi();
  };
  cv.addEventListener('pointerup', up); cv.addEventListener('pointercancel', up);
  cv.addEventListener('wheel', e => { if (!TV.B) return; e.preventDefault(); tvZoom(Math.exp(-e.deltaY * 0.0015), at(e).x); tvAsk(); }, {passive: false});
  cv.addEventListener('pointerleave', e => { if (e.pointerType === 'mouse' && !g0 && TV.cross) { TV.cross = null; tvAsk(); } });
  document.getElementById('tvTools').addEventListener('click', e => { const b = e.target.closest('[data-tool]'); if (!b) return; TV.tool = TV.tool === b.dataset.tool ? '' : b.dataset.tool; TV.pend = null; TV.sel = -1; TV.cross = null; tvUi(); });
  document.getElementById('tvBtns').addEventListener('click', e => {
    const b = e.target.closest('button'); if (!b) return;
    const s = b.dataset;
    if (s.tf) return tvTf(s.tf);
    if (s.full) return tvFull(!document.getElementById('tvBox').classList.contains('full'));
    if (s.del) { TV.dr.splice(TV.sel, 1); TV.sel = -1; tvSave(); }
    else if (s.undo) tvUndo();
    else if (s.auto) TV.fix = null;
    else if (s.fit) tvFit();
    else if (!TV.arm) { TV.arm = true; setTimeout(() => { TV.arm = false; tvUi(); }, 3000); }  // 실수로 전부 지우지 않게 두 번 누르기
    else { TV.arm = false; TV.dr = []; TV.sel = -1; tvSave(); }
    tvUi();
  });
  document.getElementById('tvSel').addEventListener('change', e => tvOpen(e.target.value));
  document.querySelector('.tvpick').addEventListener('click', e => {
    const b = e.target.closest('[data-mv]'); if (!b || !TV.L.length) return;
    const j = TV.L.findIndex(o => o.k === TV.k), n = TV.L.length;
    tvOpen(TV.L[(j + +b.dataset.mv + n) % n].k);
  });
  // 차트 밖을 누르면 고른 선·십자선 끄기
  document.addEventListener('pointerdown', e => { if (e.target === cv) return; if (TV.sel >= 0 && !e.target.closest('#tvBox')) { TV.sel = -1; tvUi(); } if (TV.cross) { TV.cross = null; tvAsk(); } });
  document.addEventListener('keydown', e => {
    if (!document.querySelector('.tabs button.on[data-tab=tv]') || /INPUT|TEXTAREA|SELECT/.test(e.target.tagName)) return;
    if (e.key === 'Escape') { if (document.getElementById('tvBox').classList.contains('full')) tvFull(false); TV.tool = ''; TV.pend = null; TV.sel = -1; tvUi(); }
    if ((e.key === 'Delete' || e.key === 'Backspace') && TV.dr[TV.sel]) { TV.dr.splice(TV.sel, 1); TV.sel = -1; tvSave(); tvUi(); }
  });
}
