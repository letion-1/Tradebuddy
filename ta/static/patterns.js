// Chart patterns: repeated peaks/lows and candlestick patterns. Draws on the Charts canvas through
// drawPatterns(), called by drawChart() in index.html, and builds its own card, checkbox and Learn guide.
(() => {
  const DIR = {up:["▲","--up","Traders read it as: up"], down:["▼","--down","Traders read it as: down"], wait:["◆","--warn","Traders read it as: undecided"]};
  let lib = null, shownFor = null;
  const when = ts => new Date(ts*1000).toLocaleString(undefined, {weekday:"short", day:"numeric", month:"short", hour:"2-digit", minute:"2-digit"});
  const record = p => `Our test: seen ${num(p.tested[0],0)} times, went that way ${p.tested[1]}% of the time. Any random candle: ${p.tested[2]}%.`;
  const doji = "Our test: after a doji, price was just as likely to go up as down.";
  const tested = p => p.dir === "wait" ? doji : record(p);

  // checkbox + card
  const lab = document.createElement("label");
  lab.dataset.tip = "Marks prices where the chart turned back 3 or more times, and well-known candle shapes.";
  lab.innerHTML = `<input type="checkbox" id="ov-pat" checked>Patterns`;
  document.querySelector("#charts .ovl").append(lab);
  lab.firstChild.onchange = () => drawChart();
  const card = document.createElement("div");
  card.className = "card"; card.innerHTML = `<h3>Patterns on this chart</h3><div id="ch-pat" class="muted">Pick a market.</div>`;
  $("#ch-read").closest(".card").before(card);

  function candleHtml(c){
    const p = lib[c.key], [sym, col, says] = DIR[p.dir];
    return `<div class="read-item"><b>${esc(when(c.ts))}</b><span><i style="font-style:normal;color:var(${col})">${sym}</i> ${esc(p.name)}</span>
      <p>${esc(p.looks)} ${esc(p.means)} <i>${says}.</i></p><p>${esc(tested(p))}</p></div>`;
  }
  function fillCard(pat, hoverTs){
    const key = [chart.key, chart.tf, chart.data.candles.at(-1)[0], hoverTs].join();
    if(key === shownFor) return;
    shownFor = key;
    const hit = hoverTs == null ? [] : pat.candles.filter(c => c.ts === hoverTs);
    if(hit.length){ $("#ch-pat").innerHTML = hit.map(candleHtml).join(""); return }
    const lv = pat.levels.slice(0,3).map(v => `<div class="read-item"><b>${v.status==="active" ? "Watching now" : v.status==="broken" ? "Broken" : "Old"}</b>
      <span>${v.count} ${v.kind==="peak" ? "matching peaks" : "matching lows"} at ${fmtp(v.price)}</span><p>${esc(v.text)}</p></div>`).join("");
    const last = pat.candles.slice(-2).reverse().map(candleHtml).join("");
    $("#ch-pat").innerHTML = (lv || `<div class="read-item"><p>No price on this chart has turned back 3 times yet.</p></div>`) + last
      + `<p style="font-size:14px;margin:10px 0 0">Point at a marked candle to read about it. Patterns describe what happened. They don't tell you what comes next.</p>`;
  }

  window.drawPatterns = (g, {cd, X, Y, pTop, ph, L, pw, step}) => {
    const pat = chart.data && chart.data.patterns;
    if(!pat || !lib) return;
    const at = new Map(cd.map((k,i) => [k[0], i])), hv = chart.hover != null ? cd[chart.hover] : null;
    fillCard(pat, hv && hv[0]);
    if(!$("#ov-pat").checked) return;
    g.save();
    g.beginPath(); g.rect(L, pTop, pw, ph); g.clip();
    g.font = "600 12px " + getComputedStyle(document.body).fontFamily; g.textAlign = "center"; g.textBaseline = "middle";
    const idx = ts => { if(ts <= cd[0][0]) return 0; let j = cd.length-1; while(j > 0 && cd[j][0] > ts) j--; return j };
    const inView = v => (v.end ?? Infinity) >= cd[0][0] && v.touches[0] <= cd.at(-1)[0];
    pat.levels.filter(inView).filter((v,i) => v.status === "active" || i < 4).forEach(v => {
      const live = v.status === "active", col = css(v.kind==="peak" ? "--down" : "--up");
      const x0 = X(idx(v.touches[0])), x1 = live ? L+pw : X(idx(v.end ?? v.touches.at(-1)));
      g.globalAlpha = live ? .14 : .06; g.fillStyle = col;
      g.fillRect(x0, Math.min(Y(v.near), Y(v.far)), x1-x0, Math.abs(Y(v.near)-Y(v.far)));
      g.globalAlpha = live ? 1 : .5; g.strokeStyle = col; g.lineWidth = 1.5; g.setLineDash([6,4]);
      g.beginPath(); g.moveTo(x0, Y(v.price)); g.lineTo(x1, Y(v.price)); g.stroke(); g.setLineDash([]);
      v.touches.forEach((ts,k) => { const i = at.get(ts); if(i == null) return;
        const y = v.kind==="peak" ? Y(cd[i][2])-14 : Y(cd[i][3])+14;
        g.fillStyle = col; g.beginPath(); g.arc(X(i), y, 9, 0, 7); g.fill(); g.fillStyle = "#fff"; g.fillText(String(v.skipped+k+1), X(i), y+.5) });
      g.globalAlpha = 1;
    });
    // zoomed out: only the newest few, so the marks don't bury the candles
    const vis = pat.candles.filter(c => at.has(c.ts) && (lib[c.key].dir !== "wait" || step >= 8)).slice(step < 5 ? -15 : -80);
    let nameEnd = -1;
    vis.forEach(c => { const i = at.get(c.ts), p = lib[c.key], up = p.dir !== "down", y = up ? Y(cd[i][3])+9 : Y(cd[i][2])-9;
      g.fillStyle = css(DIR[p.dir][1]); g.font = "10px sans-serif"; g.fillText(DIR[p.dir][0], X(i), y);
      g.font = "11px sans-serif"; const half = g.measureText(p.name).width/2;
      if(step >= 9 && X(i)-half > nameEnd+6){ nameEnd = X(i)+half; g.fillText(p.name, X(i), y + (up ? 13 : -13)) } });
    g.restore();
  };

  // ---- Learn page: every pattern drawn, [open, high, low, close] on a 0-100 scale
  const PIC = {
    doji:[[50,85,15,50]], hammer:[[90,94,70,74],[74,78,52,56],[52,62,15,60]], hanging_man:[[20,42,16,38],[38,60,34,56],[64,68,22,60]],
    shooting_star:[[12,34,8,30],[30,52,26,48],[56,94,46,49]], inverted_hammer:[[92,96,70,74],[74,78,50,54],[42,86,38,49]],
    bull_engulfing:[[70,75,42,46],[40,86,36,80]], bear_engulfing:[[32,60,28,56],[62,66,16,22]],
    morning_star:[[88,92,42,46],[36,44,26,40],[44,86,40,80]], evening_star:[[14,58,10,54],[62,74,56,66],[56,60,16,20]],
    three_soldiers:[[12,40,8,36],[32,64,28,60],[56,92,52,88]], three_crows:[[88,92,60,64],[68,72,36,40],[44,48,10,14]],
    triple:[[20,60,16,56],[56,84,50,62],[60,64,30,34],[34,84,30,64],[62,66,32,36],[36,85,32,60],[58,62,28,32],[32,66,28,62]]};
  const pic = k => { const a = PIC[k], w = k==="triple" ? 14 : 20;
    return `<svg viewBox="0 0 ${a.length*w+10} 100" height="84" aria-hidden="true">` + a.map(([o,h,l,c],i) => { const x = 5+w*i+w/2, col = `var(${c>=o?"--up":"--down"})`;
      return `<line x1="${x}" x2="${x}" y1="${100-h}" y2="${100-l}" stroke="${col}" stroke-width="1.5"/><rect x="${x-w*.3}" y="${100-Math.max(o,c)}" width="${w*.6}" height="${Math.max(2,Math.abs(c-o))}" fill="${col}"/>` }).join("")
      + (k==="triple" ? `<line x1="4" x2="${a.length*w+6}" y1="15" y2="15" stroke="var(--down)" stroke-dasharray="4 3"/>` : "") + `</svg>` };
  const row = (k, name, body, test) => `<div style="display:flex;gap:18px;align-items:center;padding:12px 0;border-top:1px solid var(--line)">
      <div style="width:130px;flex:none;text-align:center">${pic(k)}</div><div><b>${esc(name)}</b><div>${body}</div><div class="muted" style="font-size:14px">${esc(test)}</div></div></div>`;
  api("/api/patterns").then(r => {
    lib = Object.fromEntries(r.candles.map(p => [p.key, p]));
    const t = r.levels.peak, guide = document.createElement("div");
    guide.className = "card"; guide.id = "pattern-guide";
    guide.innerHTML = `<h3>Chart patterns, drawn</h3><p>Green candles closed higher than they opened, red ones lower. The thin lines show how far price reached.
      The pictures teach you to read what buyers and sellers did. On ${r.markets} of your markets, none of them told us where price goes next any better than chance, so don't trade on a shape alone.</p>`
      + row("triple", "Three matching peaks", "Price climbs to about the same level three times and turns back each time. That level is called resistance. Three matching lows are called support.",
          `Our test: seen ${num(t[0],0)} times. A 4th turn came ${t[1]}% of the time, a break through ${t[2]}%, no return ${t[3]}%. Random charts gave a 4th turn ${t[4]}% of the time.`)
      + r.candles.map(p => row(p.key, p.name, `${esc(p.looks)} ${esc(p.means)} <i style="color:var(${DIR[p.dir][1]})">${DIR[p.dir][2]}.</i>`, tested(p))).join("");
    $("#gloss").closest(".card").before(guide);
    if(current === "charts") drawChart();
  }).catch(() => {});
})();
