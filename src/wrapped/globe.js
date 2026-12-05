// Deliberately simplified coastline polylines, in latitude/longitude degrees.
const outlines = [
  [[72,-167],[70,-140],[76,-105],[72,-84],[62,-65],[49,-54],[46,-66],[30,-81],[25,-81],[30,-90],[21,-97],[18,-94],[15,-87],[8,-79],[10,-84],[22,-105],[32,-117],[46,-124],[59,-140],[58,-154],[65,-165],[72,-167]],
  [[12,-72],[7,-56],[1,-48],[-7,-35],[-23,-42],[-40,-62],[-55,-67],[-54,-73],[-36,-74],[-15,-76],[-4,-81],[6,-78],[12,-72]],
  [[60,-43],[67,-52],[76,-71],[83,-43],[80,-19],[69,-22],[60,-43]],
  [[36,-9],[44,-9],[48,-4],[51,4],[58,7],[71,28],[69,48],[73,74],[78,105],[71,139],[68,167],[64,180],[59,163],[52,156],[45,141],[35,129],[33,121],[24,118],[17,108],[8,104],[1,104],[6,98],[20,93],[22,86],[8,77],[20,71],[27,65],[25,58],[19,54],[12,44],[28,34],[37,36],[42,28],[39,23],[45,15],[38,15],[43,8],[42,3],[37,-2],[36,-9]],
  [[36,-7],[37,10],[33,26],[30,33],[12,44],[10,51],[-5,41],[-14,40],[-26,32],[-35,19],[-26,15],[-12,13],[3,9],[4,0],[13,-17],[22,-16],[36,-7]],
  [[-13,49],[-17,50],[-26,45],[-23,43],[-13,49]],
  [[-12,132],[-17,140],[-12,142],[-19,148],[-29,154],[-39,147],[-35,139],[-31,131],[-34,116],[-23,114],[-15,124],[-12,132]],
  [[-35,173],[-42,174],[-47,167],[-45,167],[-39,173],[-35,173]],
  [[-5,96],[-6,106],[-8,114],[-8,120],[-10,125]],
  [[-2,131],[-4,140],[-10,151],[-4,146],[-1,132]],
  [[34,130],[35,137],[40,141],[45,142]],
  [[50,-5],[51,1],[55,-2],[59,-5],[56,-7],[50,-5]],
];

const radians = Math.PI / 180;

function point(lat, lon) {
  const phi = lat * radians;
  const theta = lon * radians;
  return [Math.cos(phi) * Math.cos(theta), Math.cos(phi) * Math.sin(theta), Math.sin(phi)];
}

const dot = ([x, y, z], [a, b, c]) => x * a + y * b + z * c;
const normalize = (vector) => {
  const length = Math.hypot(...vector);
  return vector.map((value) => value / length);
};

function sphericalPath(start, end) {
  const cosine = Math.max(-1, Math.min(1, dot(start, end)));
  const arc = Math.acos(cosine);
  if (arc < 0.00001) return () => start;
  const direction = cosine < -0.999999
    ? normalize([-start[1], start[0], 0])
    : normalize(end.map((coord, index) => coord - start[index] * cosine));
  return (progress) => {
    const angle = arc * progress;
    return start.map((coord, index) => coord * Math.cos(angle) + direction[index] * Math.sin(angle));
  };
}

const coastDots = outlines.flatMap((outline) => outline.slice(1).flatMap(([lat, lon], index) => {
  const [lastLat, lastLon] = outline[index];
  const steps = Math.ceil(Math.hypot(lat - lastLat, lon - lastLon) / 1.8);
  return Array.from({ length: steps }, (_, step) => (
    point(lastLat + (lat - lastLat) * step / steps, lastLon + (lon - lastLon) * step / steps)
  ));
}));
const graticule = [];
for (let lat = -75; lat <= 75; lat += 15) {
  for (let lon = -180; lon < 180; lon += 7.5) graticule.push(point(lat, lon));
}
for (let lon = -180; lon < 180; lon += 30) {
  for (let lat = -80; lat <= 80; lat += 5) graticule.push(point(lat, lon));
}

export function mountWrappedGlobe(canvas, { home, twin }, reduceMotion) {
  const ctx = canvas.getContext("2d");
  if (!ctx) return null;
  const homePoint = point(home.lat, home.lon);
  const twinPoint = point(twin.lat, twin.lon);
  const route = sphericalPath(homePoint, twinPoint);
  const arc = Array.from({ length: 85 }, (_, index) => route(index / 84));
  let started = performance.now();
  const duration = 4100;
  let frame = 0;

  function draw(now) {
    const progress = reduceMotion ? 0.5 : Math.max(0, Math.min(1, (now - started - 450) / duration));
    drawFrame(progress);
  }

  function drawFrame(progress) {
    const center = route(progress * progress * (3 - 2 * progress));
    const east = normalize([-center[1], center[0], 0]);
    const north = [-center[2] * east[1], center[2] * east[0], center[0] * east[1] - center[1] * east[0]];
    const width = canvas.width;
    const height = canvas.height;
    const radius = Math.min(width, height) * 0.39;
    const cx = width / 2;
    const cy = height / 2;
    const project = (position, elevation = 1) => [
      cx + dot(position, east) * radius * elevation,
      cy - dot(position, north) * radius * elevation,
      dot(position, center)
    ];

    ctx.clearRect(0, 0, width, height);
    const ocean = ctx.createRadialGradient(cx - radius / 3, cy - radius / 3, 0, cx, cy, radius);
    ocean.addColorStop(0, "#302a47");
    ocean.addColorStop(1, "#12131e");
    ctx.fillStyle = ocean;
    ctx.strokeStyle = "#978fcb";
    ctx.lineWidth = Math.max(1, radius * 0.006);
    ctx.beginPath();
    ctx.arc(cx, cy, radius, 0, Math.PI * 2);
    ctx.fill();
    ctx.stroke();

    function dots(positions, fill, size) {
      ctx.fillStyle = fill;
      for (const position of positions) {
        const [x, y, depth] = project(position);
        if (depth <= 0) continue;
        ctx.globalAlpha = 0.26 + depth * 0.7;
        ctx.beginPath();
        ctx.arc(x, y, size, 0, Math.PI * 2);
        ctx.fill();
      }
      ctx.globalAlpha = 1;
    }
    dots(graticule, "#756d9c", Math.max(0.6, radius * 0.009));
    dots(coastDots, "#b4b8e8", Math.max(0.8, radius * 0.012));

    if (!twin.is_same_zone) {
      ctx.beginPath();
      let visible = false;
      arc.forEach((position, index) => {
        const [x, y, depth] = project(position, 1 + 0.16 * Math.sin(index / (arc.length - 1) * Math.PI));
        if (depth > -0.02) {
          if (visible) ctx.lineTo(x, y);
          else ctx.moveTo(x, y);
        }
        visible = depth > -0.02;
      });
      ctx.strokeStyle = "#d7fea2";
      ctx.shadowColor = "#b1fc8c";
      ctx.shadowBlur = radius * 0.08;
      ctx.lineWidth = Math.max(1.5, radius * 0.015);
      ctx.stroke();
    }

    for (const [position, color] of [[homePoint, "#bfc2ff"], [twinPoint, "#d7fea2"]]) {
      const [x, y, depth] = project(position);
      if (depth <= 0) continue;
      ctx.shadowColor = color;
      ctx.shadowBlur = radius * 0.13;
      ctx.strokeStyle = color;
      ctx.fillStyle = color;
      ctx.beginPath();
      ctx.arc(x, y, radius * 0.052, 0, Math.PI * 2);
      ctx.stroke();
      ctx.beginPath();
      ctx.arc(x, y, radius * 0.024, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.shadowBlur = 0;
  }

  function resize() {
    const scale = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.max(1, Math.round(canvas.clientWidth * scale));
    canvas.height = Math.max(1, Math.round(canvas.clientHeight * scale));
    draw(performance.now());
  }

  function tick(now) {
    draw(now);
    if (now - started < duration + 450) frame = requestAnimationFrame(tick);
  }

  const observer = new ResizeObserver(resize);
  observer.observe(canvas);
  resize();
  if (!reduceMotion) frame = requestAnimationFrame(tick);
  return {
    renderStatic() { drawFrame(0.5); },
    setReducedMotion(next) {
      if (next === reduceMotion) return;
      reduceMotion = next;
      if (next) {
        cancelAnimationFrame(frame);
        draw(performance.now());
      } else {
        started = performance.now();
        draw(started);
        frame = requestAnimationFrame(tick);
      }
    },
    destroy() {
      cancelAnimationFrame(frame);
      observer.disconnect();
    }
  };
}
