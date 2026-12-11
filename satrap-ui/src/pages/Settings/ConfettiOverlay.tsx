import { forwardRef, useEffect, useImperativeHandle, useRef } from 'react';
import { createPortal } from 'react-dom';

export interface ConfettiHandle {
  burstAt: (x: number, y: number, count?: number) => void;
  burstCannons: () => void;
}

interface Particle {
  x: number;
  y: number;
  vx: number;
  vy: number;
  w: number;
  h: number;
  color: string;
  rotation: number;
  vr: number;
  tilt: number;
  vtilt: number;
  life: number;
  maxLife: number;
  shape: 'ribbon' | 'confetti' | 'dot';
}

const SOFT_MAX_PARTICLES = 1600;
const HARD_MAX_PARTICLES = 2400;

const PALETTE = [
  '#3b82f6', // 主题蓝
  '#8b5cf6', // 极光紫
  '#14b8a6', // 青绿
  '#ec4899', // 粉彩
  '#f97316', // 暖橙
  '#22c55e', // 翠绿
  '#f59e0b', // 金珀
];

function isReducedMotion(): boolean {
  if (typeof window === 'undefined' || typeof document === 'undefined') return false;
  if (document.documentElement.dataset.motion === 'reduced') return true;
  return Boolean(window.matchMedia?.('(prefers-reduced-motion: reduce)').matches);
}

/**
 * 全屏无阻塞 Canvas 彩条喷射层
 *
 * 粒子清空后自动停帧, 仅在触发瞬间占用渲染循环
 */
export const ConfettiOverlay = forwardRef<ConfettiHandle>(function ConfettiOverlay(_props, ref) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const particlesRef = useRef<Particle[]>([]);
  const rafRef = useRef<number | null>(null);
  const lastTimeRef = useRef<number>(0);

  const ensureLoop = useRef<() => void>(() => undefined);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    const resize = () => {
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const width = window.innerWidth;
      const height = window.innerHeight;
      canvas.width = Math.round(width * dpr);
      canvas.height = Math.round(height * dpr);
      canvas.style.width = `${width}px`;
      canvas.style.height = `${height}px`;
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    };

    resize();
    window.addEventListener('resize', resize);

    const step = (now: number) => {
      const dt = lastTimeRef.current ? Math.min(0.05, (now - lastTimeRef.current) / 1000) : 1 / 60;
      lastTimeRef.current = now;

      const width = window.innerWidth;
      const height = window.innerHeight;
      ctx.clearRect(0, 0, width, height);

      const list = particlesRef.current;
      const alive: Particle[] = [];

      for (let i = 0; i < list.length; i++) {
        const p = list[i];
        p.life += dt;
        if (p.life >= p.maxLife || p.y > height + 60) continue;

        const drag = Math.pow(0.985, dt * 60);
        p.vx *= drag;
        p.vy = p.vy * drag + 680 * dt;
        p.x += p.vx * dt;
        p.y += p.vy * dt;
        p.rotation += p.vr * dt;
        p.tilt += p.vtilt * dt;

        const progress = p.life / p.maxLife;
        const alpha = progress > 0.72 ? Math.max(0, 1 - (progress - 0.72) / 0.28) : 1;
        const flipScale = 0.25 + 0.75 * Math.abs(Math.cos(p.tilt));

        ctx.save();
        ctx.globalAlpha = alpha;
        ctx.translate(p.x, p.y);
        ctx.rotate(p.rotation);
        ctx.scale(1, flipScale);
        ctx.fillStyle = p.color;

        if (p.shape === 'dot') {
          ctx.beginPath();
          ctx.arc(0, 0, p.w * 0.55, 0, Math.PI * 2);
          ctx.fill();
        } else {
          ctx.beginPath();
          ctx.roundRect(-p.w / 2, -p.h / 2, p.w, p.h, p.shape === 'ribbon' ? 2 : 1.5);
          ctx.fill();
        }
        ctx.restore();

        alive.push(p);
      }

      particlesRef.current = alive;
      if (alive.length > 0) {
        rafRef.current = window.requestAnimationFrame(step);
      } else {
        rafRef.current = null;
        lastTimeRef.current = 0;
        ctx.clearRect(0, 0, width, height);
      }
    };

    ensureLoop.current = () => {
      if (rafRef.current !== null) return;
      lastTimeRef.current = 0;
      rafRef.current = window.requestAnimationFrame(step);
    };

    return () => {
      window.removeEventListener('resize', resize);
      if (rafRef.current !== null) {
        window.cancelAnimationFrame(rafRef.current);
        rafRef.current = null;
      }
      particlesRef.current = [];
    };
  }, []);

  const spawnFan = (
    originX: number,
    originY: number,
    count: number,
    angleCenterRad: number,
    spreadRad: number,
    minSpeed: number,
    maxSpeed: number,
  ) => {
    const reduced = isReducedMotion();
    const total = reduced ? Math.max(8, Math.round(count * 0.35)) : count;
    const speedFactor = reduced ? 0.55 : 1;

    for (let i = 0; i < total; i++) {
      const angle = angleCenterRad + (Math.random() - 0.5) * spreadRad;
      const speed = (minSpeed + Math.random() * (maxSpeed - minSpeed)) * speedFactor;
      const roll = Math.random();
      const shape: Particle['shape'] = roll < 0.42 ? 'ribbon' : roll < 0.85 ? 'confetti' : 'dot';
      particlesRef.current.push({
        x: originX + (Math.random() - 0.5) * 14,
        y: originY + (Math.random() - 0.5) * 10,
        vx: Math.cos(angle) * speed,
        vy: Math.sin(angle) * speed,
        w: shape === 'ribbon' ? 11 + Math.random() * 6 : shape === 'confetti' ? 7 + Math.random() * 4 : 5 + Math.random() * 3,
        h: shape === 'ribbon' ? 4 + Math.random() * 2.5 : shape === 'confetti' ? 5 + Math.random() * 3 : 5,
        color: PALETTE[Math.floor(Math.random() * PALETTE.length)],
        rotation: Math.random() * Math.PI * 2,
        vr: (Math.random() - 0.5) * 10,
        tilt: Math.random() * Math.PI * 2,
        vtilt: 5 + Math.random() * 7,
        life: 0,
        maxLife: reduced ? 1.15 + Math.random() * 0.5 : 1.7 + Math.random() * 0.9,
        shape,
      });
    }

    // 提高粒子容量, 仅在超载时平滑加速最旧粒子淡出, 避免上一波彩条被瞬间吞掉
    const overflow = particlesRef.current.length - SOFT_MAX_PARTICLES;
    if (overflow > 0) {
      for (let i = 0; i < overflow; i++) {
        const p = particlesRef.current[i];
        const fadeStart = p.maxLife * 0.82;
        if (p.life < fadeStart) {
          p.life = fadeStart;
        }
      }
    }
    if (particlesRef.current.length > HARD_MAX_PARTICLES) {
      particlesRef.current.splice(0, particlesRef.current.length - HARD_MAX_PARTICLES);
    }
    ensureLoop.current();
  };

  useImperativeHandle(ref, () => ({
    burstAt: (x, y, count = 34) => {
      spawnFan(x, y, count, -Math.PI / 2, Math.PI * 1.15, 220, 620);
    },
    burstCannons: () => {
      if (typeof window === 'undefined') return;
      const w = window.innerWidth;
      const h = window.innerHeight;
      spawnFan(w * 0.14, h * 0.86, 62, -Math.PI * 0.34, Math.PI * 0.34, 480, 920);
      spawnFan(w * 0.86, h * 0.86, 62, -Math.PI * 0.66, Math.PI * 0.34, 480, 920);
    },
  }));

  if (typeof document === 'undefined') return null;
  return createPortal(
    <canvas
      ref={canvasRef}
      aria-hidden
      className="pointer-events-none fixed inset-0 z-[150]"
    />,
    document.body,
  );
});
