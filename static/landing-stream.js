// Slipstream Classic. The sample text and hex are decorative, never user data.
(() => {
  'use strict';
  const stream = document.querySelector('.fh-stream');
  const canvas = stream.querySelector('canvas');
  const g = canvas.getContext('2d');
  if (!g) return;
  const pause = stream.querySelector('input');
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const { sin, cos, abs, min, max, floor, exp } = Math;
  const clamp = x => max(0, min(1, x));
  let w, h, mid, amp, dpr, colors, composite;
  let t = 0, last = 0, frame = 0, visible = false;

  // Keep the same particle distribution and strings across resizes.
  let seed = 49831;
  function rand() {
    seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
    return seed / 4294967296;
  }
  const seeds = Array.from({length: 2300}, () => [rand(), rand(), rand(), rand(), rand()]);
  const rows = [
    ['travel.pdf', 'room 24', 'draft.txt', '18:30', 'book flight', 'home.mov'],
    ['meet at noon', 'notes.md', 'call me', 'lake.jpg', 'our plans', 'sound.wav'],
    ['ideas.txt', 'photo.png', 'april.zip', 'work.pdf', 'hello world', 'map.svg']
  ].map(words => {
    const clear = words.join('     ') + '     ';
    const cipher = Array.from(clear, (_, i) => i % 5 === 4 ? ' ' : floor(rand() * 16).toString(16).toUpperCase()).join('');
    return {clear, cipher};
  });

  function light(x, y, rx, ry, color, alpha) {
    g.save();
    g.translate(x, y);
    g.scale(rx, ry);
    const glow = g.createRadialGradient(0, 0, 0, 0, 0, 1);
    glow.addColorStop(0, color);
    glow.addColorStop(.26, color + '70');
    glow.addColorStop(.61, color + '1c');
    glow.addColorStop(1, color + '00');
    g.fillStyle = glow;
    g.globalAlpha = alpha;
    g.fillRect(-1, -1, 2, 2);
    g.restore();
  }

  function blend(x1, y1, x2, y2, ...stops) {
    const gradient = g.createLinearGradient(x1, y1, x2, y2);
    stops.forEach((color, i) => gradient.addColorStop(i / (stops.length - 1), color));
    return gradient;
  }

  function stroke(color, width, opacity) {
    g.strokeStyle = color;
    g.lineWidth = width;
    g.globalAlpha = opacity;
    g.stroke();
  }

  function point(x, y, r, color, opacity) {
    g.globalAlpha = opacity;
    g.fillStyle = color;
    g.fillRect(x - r/2, y - r/2, r, r);
  }

  // Draw cached glyphs at fractional positions. Direct fillText snaps baselines to whole pixels.
  const glyphs = new Map();
  function letter(ch, x, y, fs, color, opacity) {
    if (ch === ' ' || !opacity) return;
    const id = ch + fs + color;
    let tile = glyphs.get(id);
    if (!tile) {
      const unit = Math.ceil(fs * dpr), size = unit + 8;
      tile = document.createElement('canvas');
      tile.width = tile.height = size;
      const c = tile.getContext('2d');
      c.font = unit + 'px ui-monospace,Menlo,Consolas,monospace';
      c.textAlign = 'center';
      c.textBaseline = 'middle';
      c.fillStyle = color;
      c.fillText(ch, size/2, size/2);
      glyphs.set(id, tile);
    }
    const edge = tile.width / dpr;
    g.globalAlpha = opacity;
    g.drawImage(tile, x - edge/2, y - edge/2, edge, edge);
  }

  // One changing curve guides the fibers, sparks and text through the same narrow center.
  function field(u) {
    const f = 1 - exp(-u*u*9), phase = 5.6*u - t*.54;
    const center = f * min(1, w/860) * (.12*sin(phase) + .06*cos(2.1*phase + .47*t));
    return [center, .12 + f*(.74 + .085*sin(4*u - t*.71)),
      f*(.105*sin(4.7*u - t*.64) + .047*sin(8*u + t*.29)), f*.105*cos(7.6*u - t*.68)];
  }

  function fibers(narrow) {
    const n = narrow ? 64 : min(128, Math.ceil(w/10));
    const samples = Array.from({length: n + 1}, (_, i) => field(i*2/n - 1));
    // Space the strands across each band instead of overpainting overlapping paths.
    const strands = 32;
    for (let i = 0; i < strands; i++) {
      const [,b,c,d] = seeds[i+43], sign = i%2 ? 1 : -1;
      const a = (2*floor(i/2) + b*2) / strands;
      const v = sign*(.53 + a*.43), k = sign*(a*2.9 + .35*b) + t*.23;
      const sk = sin(k), ck = cos(k);
      g.beginPath();
      for (let j = 0; j <= n; j++) {
        const p = samples[j];
        g.lineTo(w*j/n - mid, amp*(p[0] + v*p[1] + p[2]*sk + p[3]*ck));
      }
      stroke(i%8 < 2 ? colors.gleam : colors.tone, .53 + .59*c, .19 + .29*d*d);
      if (i%8 < 2) stroke(colors.tone, 4, .052);
    }
  }

  function sparks(narrow) {
    const count = narrow ? 560 : 1050;
    for (let i = 0; i < count; i++) {
      const [a,b,c,d,e] = seeds[i];
      const u = 2*((b + t*(.025 + c*.048))%1) - 1, x = u*mid;
      const sign = i%2 ? 1 : -1, v = sign*(.49 + a*.55), k = sign*(2.9*a + .36*e) + t*.23;
      const p = field(u), sk = sin(k), ck = cos(k);
      const y = amp*(p[0] + v*p[1] + p[2]*sk + p[3]*ck + (d-.5)*(.053 + e**4*.46)*p[1]);
      const color = x < 0 ? (e > .69 ? colors.ice : colors.blue) : (e > .69 ? colors.cipher : colors.violet);
      const opacity = .21 + .69*d;
      if (i%24 === 0) {
        const tail = min(60,w*.06)*(.25 + e), q = field(u-tail/mid);
        const back = y + amp*(q[0]-p[0] + v*(q[1]-p[1]) + sk*(q[2]-p[2]) + ck*(q[3]-p[3]));
        g.beginPath();
        g.moveTo(x-tail, back);
        g.lineTo(x, y);
        stroke(blend(x-tail,0,x,0,color+'00',color), 1.25, opacity);
        light(x,y,9,5,color,.36);
      }
      point(x,y,.56 + d*d*1.76,color,opacity);
    }
  }

  function text(narrow) {
    const speeds = narrow ? [2.3,3.25,2.7] : [3.65,5.2,4.3];
    rows.forEach(({clear, cipher}, r) => {
      const center = r === 1, fs = narrow ? (center ? 14 : 12) : (center ? 18 : 15);
      const gap = fs*.65, extent = Math.ceil(mid/gap) + 1;
      const shift = t*speeds[r] + [4,1,6][r], offset = shift - floor(shift);
      for (let i = -extent; i <= extent; i++) {
        const x = gap*(i+offset), u = x/mid, p = field(u), q = abs(u);
        const y = amp*(p[0]*.84 + (r-1)*(.046 + .248*p[1]));
        const j = ((i-floor(shift)+[13,12,20][r])%clear.length + clear.length)%clear.length;
        const opacity = clamp(abs(x)/(narrow ? 19 : 34)) * (center ? 1 : .77*clamp((q-.18)*5)) * (.46+.54*clamp((1-q)*7));
        const color = x < 0 ? (center ? colors.clear : colors.dim) : (center ? colors.cipher : colors.code);
        letter(x < 0 ? clear[j] : cipher[j], x, y, fs, color, opacity);
      }
    });
  }

  function draw() {
    const narrow = w < 620, m = min(mid*.38,172);
    g.setTransform(dpr,0,0,dpr,canvas.width/2,canvas.height*.47);
    g.clearRect(-mid-1,-h,w+2,h*2);
    g.globalCompositeOperation = composite;
    light(-mid*.58,0,mid*.95,amp*1.66,colors.left,.42);
    light(mid*.57,0,mid*.98,amp*1.61,colors.right,.46);
    light(0,0,min(mid*.83,330),amp*1.48,colors.core,.44);
    for (let i = 0; i < 250; i++) {
      const [a,b,c,d] = seeds[i];
      point(((a+t*(.005+d*.009))%1-.5)*w,(b-.5)*amp*2.73,c*1.6+.25,a<.5 ? colors.blue : colors.violet,.12+.28*d);
    }
    fibers(narrow);
    sparks(narrow);
    g.globalCompositeOperation = 'source-over';
    text(narrow);
    g.globalCompositeOperation = composite;
    light(0,0,m,amp*.51,colors.blue,.565+.065*sin(t*1.4));
    light(0,0,m*.83,amp*.13,colors.ice,.48);
    light(0,0,11,amp*1.37,colors.blue,.65);
    light(0,0,3,amp*.86,colors.ice,.88);
    g.fillStyle = colors.beam;
    g.globalAlpha = .89;
    g.fillRect(-.68,-amp*1.39,1.36,amp*2.78);
    for (let i = 0; i < 145; i++) {
      const [a,b,c,d] = seeds[1750+i], f = (a+t*(.12+c*.22))%1;
      point((b-.5)*f*m*.34,(i%2 ? -1 : 1)*f*amp*.85,.7+1.2*d,i%2 ? colors.ice : colors.cipher,(1-f)**1.8*.9);
    }
    light(0,0,46,4,colors.ice,.84);
    light(0,0,10,12,colors.clear,.76);
  }

  function resize() {
    w = canvas.clientWidth;
    h = canvas.clientHeight;
    mid = w/2;
    amp = h*.322;
    // Limit the full-width redraw to about 0.85 megapixels on high-DPI screens.
    dpr = min(2, devicePixelRatio, Math.sqrt(850000 / (w*h)));
    canvas.width = Math.round(w*dpr);
    canvas.height = Math.round(h*dpr);
    const style = getComputedStyle(stream);
    const token = name => style.getPropertyValue('--stream-' + name).trim();
    colors = {
      left:token('left'), right:token('right'), core:token('core'), blue:token('blue'), ice:token('ice'),
      violet:token('violet'), clear:token('clear'), dim:token('dim'), cipher:token('cipher'), code:token('code')
    };
    const {core, blue, ice, violet, clear, cipher, code} = colors;
    colors.tone = blend(-mid,0,mid,0,core,blue,ice,violet,token('end'));
    colors.gleam = blend(-mid,0,mid,0,blue,ice,clear,cipher,violet);
    colors.beam = blend(0,-amp*1.39,0,amp*1.39,blue+'00',ice+'88',clear,code+'99',violet+'00');
    composite = document.documentElement.dataset.theme === 'frost-dark' ? 'lighter' : 'source-over';
    glyphs.clear();
    draw();
  }

  function animate(now) {
    t += min(.05, max(0, (now-last)/1000));
    last = now;
    draw();
    frame = requestAnimationFrame(animate);
  }

  function syncMotion() {
    cancelAnimationFrame(frame);
    if (!visible || document.hidden || reduced.matches || pause.checked) return;
    last = performance.now();
    frame = requestAnimationFrame(animate);
  }

  stream.hidden = false;
  new ResizeObserver(resize).observe(canvas);
  new MutationObserver(resize).observe(document.documentElement, {attributes:true, attributeFilter:['data-theme']});
  new IntersectionObserver(([entry]) => {
    visible = entry.isIntersecting;
    syncMotion();
  }).observe(canvas);
  pause.addEventListener('change', syncMotion);
  reduced.addEventListener('change', syncMotion);
  document.addEventListener('visibilitychange', syncMotion);
})();
