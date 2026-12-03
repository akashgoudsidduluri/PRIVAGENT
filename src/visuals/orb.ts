/**
 * Stream G — 3D agent orb (zero-dependency canvas 3D).
 *
 * A real 3D object, not a CSS trick: ~240 points distributed on a
 * sphere (Fibonacci lattice) plus three tilted great-circle rings,
 * rotated in 3D and projected with a perspective divide onto a 2D
 * canvas. No runtime dependency is added (package.json stays
 * zero-dep) and nothing here touches live data — it is a visual
 * for the privacy loop, driven only by real redaction counts via
 * `pulse()` when the backend reports a new redaction.
 *
 * Performance / accessibility contract:
 * - rAF runs only while the canvas is on screen AND the tab is
 *   visible; DPR is capped at 2; ~240 points + 3 rings is trivial
 *   work per frame (60fps target, 30fps fallback is automatic —
 *   the frame just draws less often, nothing breaks).
 * - `prefers-reduced-motion: reduce` (or a `data-static` canvas)
 *   draws exactly one static frame and never starts rAF.
 * - The canvas is `aria-hidden`: it carries no information.
 *   Every number next to it is real text, never drawn into the
 *   canvas, so text stays readable at all times.
 */

export interface OrbHandle {
  /** Energy kick (0..1) — call when a real redaction lands. */
  pulse: (strength?: number) => void;
  destroy: () => void;
}

const TAU = Math.PI * 2;

function fibonacciSphere(n: number): Array<[number, number, number]> {
  const pts: Array<[number, number, number]> = [];
  const golden = Math.PI * (3 - Math.sqrt(5));
  for (let i = 0; i < n; i++) {
    const y = 1 - (i / (n - 1)) * 2;
    const r = Math.sqrt(Math.max(0, 1 - y * y));
    const theta = golden * i;
    pts.push([Math.cos(theta) * r, y, Math.sin(theta) * r]);
  }
  return pts;
}

function ringPoints(
  n: number,
  tiltX: number,
  tiltZ: number,
): Array<[number, number, number]> {
  const pts: Array<[number, number, number]> = [];
  const cx = Math.cos(tiltX);
  const sx = Math.sin(tiltX);
  const cz = Math.cos(tiltZ);
  const sz = Math.sin(tiltZ);
  for (let i = 0; i < n; i++) {
    const a = (i / n) * TAU;
    // Point on the XY great circle, then tilt around X, then around Z.
    let x = Math.cos(a);
    let y = Math.sin(a);
    let z = 0;
    const y1 = y * cx - z * sx;
    const z1 = y * sx + z * cx;
    y = y1;
    z = z1;
    const x2 = x * cz - y * sz;
    const y2 = x * sz + y * cz;
    pts.push([x2, y2, z]);
  }
  return pts;
}

export function mountOrb(canvas: HTMLCanvasElement): OrbHandle {
  const maybeCtx = canvas.getContext("2d");
  if (!maybeCtx) {
    return { pulse: () => undefined, destroy: () => undefined };
  }
  const ctx: CanvasRenderingContext2D = maybeCtx;
  const reduced =
    window.matchMedia("(prefers-reduced-motion: reduce)").matches ||
    canvas.hasAttribute("data-static");

  const sphere = fibonacciSphere(220);
  const rings = [
    ringPoints(90, 0.35, 0.0),
    ringPoints(90, 1.15, 0.5),
    ringPoints(90, -0.9, -0.4),
  ];

  let raf = 0;
  let running = false;
  let destroyed = false;
  let energy = 0; // 0..1, decays; raised by pulse()
  let rotY = 0.6;
  let rotX = 0.32;
  let targetTiltX = 0.32;
  let w = 0;
  let h = 0;
  let dpr = 1;

  function resize(): void {
    const rect = canvas.getBoundingClientRect();
    dpr = Math.min(window.devicePixelRatio || 1, 2);
    w = Math.max(1, Math.round(rect.width));
    h = Math.max(1, Math.round(rect.height));
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
  }

  function project(
    p: [number, number, number],
    radius: number,
  ): { x: number; y: number; s: number; depth: number } {
    // Rotate around Y, then tilt around X.
    const cy = Math.cos(rotY);
    const sy = Math.sin(rotY);
    const cx = Math.cos(rotX);
    const sx = Math.sin(rotX);
    const x1 = p[0] * cy + p[2] * sy;
    const z1 = -p[0] * sy + p[2] * cy;
    const y1 = p[1] * cx - z1 * sx;
    const z2 = p[1] * sx + z1 * cx;
    // Perspective: camera at z = -3.2 looking at the origin.
    const f = 3.4;
    const s = f / (f - z2);
    const cx0 = w / 2;
    const cy0 = h / 2;
    return {
      x: cx0 + x1 * radius * s,
      y: cy0 + y1 * radius * s,
      s,
      depth: z2,
    };
  }

  function draw(now: number): void {
    if (destroyed) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    const radius = Math.min(w, h) * 0.32 * (1 + energy * 0.08);
    const t = now / 1000;
    rotY += 0.0035;
    rotX += (targetTiltX + Math.sin(t * 0.4) * 0.05 - rotX) * 0.03;

    // Halo: soft concentric ring, brightens with energy.
    const haloR = radius * (1.25 + energy * 0.15);
    const halo = ctx.createRadialGradient(w / 2, h / 2, radius * 0.4, w / 2, h / 2, haloR);
    halo.addColorStop(0, `rgba(72, 72, 48, ${0.1 + energy * 0.22})`);
    halo.addColorStop(1, "rgba(72, 72, 48, 0)");
    ctx.fillStyle = halo;
    ctx.beginPath();
    ctx.arc(w / 2, h / 2, haloR, 0, TAU);
    ctx.fill();

    // Rings first (behind the points), drawn as fading polylines.
    for (let ri = 0; ri < rings.length; ri++) {
      const ring = rings[ri];
      const isPrivacy = ri === 1; // the green ring = the redaction loop
      ctx.beginPath();
      let started = false;
      for (const p of ring) {
        const q = project(p, radius * 1.08);
        if (!started) {
          ctx.moveTo(q.x, q.y);
          started = true;
        } else {
          ctx.lineTo(q.x, q.y);
        }
      }
      ctx.closePath();
      ctx.strokeStyle = isPrivacy
        ? `rgba(45, 90, 60, ${0.55 + energy * 0.4})`
        : `rgba(72, 72, 48, ${0.4 + energy * 0.25})`;
      ctx.lineWidth = isPrivacy ? 1.6 : 1.1;
      ctx.stroke();
    }

    // Sphere points: size + alpha by depth (near = bigger/brighter).
    for (const p of sphere) {
      const q = project(p, radius);
      const depth01 = (q.depth + 1) / 2; // 0 far .. 1 near
      const alpha = 0.12 + depth01 * 0.75;
      const r = 0.9 + depth01 * 1.9 + energy * 0.8;
      ctx.fillStyle = `rgba(24, 24, 24, ${alpha.toFixed(3)})`;
      ctx.beginPath();
      ctx.arc(q.x, q.y, r, 0, TAU);
      ctx.fill();
    }

    // Core: solid olive nucleus + green pulse ring.
    const core = project([0, 0, 0], radius);
    const coreR = Math.max(3, radius * 0.16);
    ctx.fillStyle = "#484830";
    ctx.beginPath();
    ctx.arc(core.x, core.y, coreR, 0, TAU);
    ctx.fill();
    if (energy > 0.02) {
      ctx.strokeStyle = `rgba(45, 90, 60, ${(energy * 0.9).toFixed(3)})`;
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.arc(core.x, core.y, coreR + (1 - energy) * radius * 0.5, 0, TAU);
      ctx.stroke();
    }

    energy = Math.max(0, energy - 0.012);
    if (!reduced) {
      raf = requestAnimationFrame(draw);
    }
  }

  function start(): void {
    if (running || destroyed || reduced) return;
    running = true;
    raf = requestAnimationFrame(draw);
  }

  function stop(): void {
    running = false;
    cancelAnimationFrame(raf);
  }

  resize();
  const ro = new ResizeObserver(() => {
    resize();
    if (reduced) draw(0);
  });
  ro.observe(canvas);

  const io = new IntersectionObserver(entries => {
    for (const e of entries) {
      if (e.isIntersecting && !document.hidden) start();
      else stop();
    }
  });
  io.observe(canvas);

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) stop();
    else start();
  });

  canvas.addEventListener("pointermove", ev => {
    const rect = canvas.getBoundingClientRect();
    const nx = (ev.clientX - rect.left) / Math.max(1, rect.width) - 0.5;
    const ny = (ev.clientY - rect.top) / Math.max(1, rect.height) - 0.5;
    targetTiltX = 0.32 + ny * 0.35;
    void nx;
  });

  // First paint: one frame immediately so the orb is never blank.
  draw(0);
  if (!reduced) start();

  return {
    pulse: (strength = 1) => {
      energy = Math.min(1, energy + Math.max(0.15, Math.min(1, strength)));
      if (reduced) draw(0);
    },
    destroy: () => {
      destroyed = true;
      stop();
      ro.disconnect();
      io.disconnect();
    },
  };
}
