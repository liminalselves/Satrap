import { useEffect, useRef, useState, type PointerEvent as ReactPointerEvent } from 'react';
import { createPortal } from 'react-dom';
import { Sparkles, X } from 'lucide-react';
import { Logo } from '@/components/common/Logo';
import { Badge, Button, IconButton } from '@/components/kit';
import { usePresence } from '@/hooks/usePresence';
import { useScrollEdges } from '@/hooks/useScrollEdges';
import { cn } from '@/utils/cn';
import { registerEscapeLayer } from '@/utils/overlayStack';
import { resolveReleaseNote, versionEasterEggContent } from './versionEasterEggContent';

interface RotationState {
  x: number;
  y: number;
}

interface DragSample {
  x: number;
  y: number;
  t: number;
}

interface DragTracker {
  pointerId: number;
  startX: number;
  startY: number;
  lastX: number;
  lastY: number;
  samples: DragSample[];
  moved: boolean;
  startedOnCard: boolean;
}

const DEFAULT_ROTATION: RotationState = { x: 0, y: 0 };
// 在 -6px 到 +6px 间分布多层同圆角透明切片, 仅保留边缘轮廓以消除叠加雾感
const ACRYLIC_SLICES_Z = [-6, -4.8, -3.6, -2.4, -1.2, 0, 1.2, 2.4, 3.6, 4.8, 6];

function clampTiltX(value: number): number {
  return Math.max(-55, Math.min(55, value));
}

function clampVelocity(value: number): number {
  return Math.max(-26, Math.min(26, value));
}

function isReducedMotion(): boolean {
  if (typeof window === 'undefined' || typeof document === 'undefined') return false;
  if (document.documentElement.dataset.motion === 'reduced') return true;
  return Boolean(window.matchMedia?.('(prefers-reduced-motion: reduce)').matches);
}

/**
 * 全屏 3D 亚克力版本纪念卡彩蛋浮层
 *
 * 具备 14px 实体厚度 (切片圆角 + 四侧亚克力侧壁) 与高透折射反光;
 * 支持按住鼠标左键任意角度自由旋转与惯性滑行, 背面直接展示当前版本更新内容,
 * 所有展示文案统一读取 versionEasterEgg.json
 */
export function VersionEasterEgg({
  open,
  version,
  revision,
  onClose,
  onBurstAt,
  onBurstCannons,
}: {
  open: boolean;
  version: string;
  revision?: string | null;
  onClose: () => void;
  onBurstAt: (x: number, y: number, count?: number) => void;
  onBurstCannons: () => void;
}) {
  const { mounted, state } = usePresence(open, 220);
  const [rotation, setRotation] = useState<RotationState>(DEFAULT_ROTATION);
  const [dragging, setDragging] = useState(false);

  const stageRef = useRef<HTMLDivElement>(null);
  const cardBoundsRef = useRef<HTMLDivElement>(null);
  const notesScrollRef = useRef<HTMLDivElement>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  const rotRef = useRef<RotationState>(DEFAULT_ROTATION);
  const dragRef = useRef<DragTracker | null>(null);
  const inertiaRafRef = useRef<number | null>(null);
  const inertiaVelRef = useRef<{ vx: number; vy: number }>({ vx: 0, vy: 0 });
  const inertiaTimeRef = useRef<number>(0);

  const showingBack = Math.cos((rotation.y * Math.PI) / 180) < 0;

  useScrollEdges(notesScrollRef, [open, showingBack, version]);

  const stopInertia = () => {
    if (inertiaRafRef.current !== null) {
      window.cancelAnimationFrame(inertiaRafRef.current);
      inertiaRafRef.current = null;
    }
    inertiaVelRef.current = { vx: 0, vy: 0 };
    inertiaTimeRef.current = 0;
  };

  useEffect(() => {
    if (!open) {
      stopInertia();
      dragRef.current = null;
      setDragging(false);
      return;
    }
    stopInertia();
    dragRef.current = null;
    rotRef.current = DEFAULT_ROTATION;
    setRotation(DEFAULT_ROTATION);
    setDragging(false);
    return registerEscapeLayer(() => onCloseRef.current());
  }, [open]);

  useEffect(() => () => {
    stopInertia();
  }, []);

  if (!mounted || typeof document === 'undefined') return null;

  const closing = state === 'closing';
  const { ui } = versionEasterEggContent;
  const resolved = resolveReleaseNote(version);
  const entry = resolved.entry;
  const shortRevision = revision ? revision.slice(0, 7) : '';

  const startInertia = (initialVx: number, initialVy: number) => {
    stopInertia();
    if (isReducedMotion()) return;
    inertiaVelRef.current = { vx: initialVx, vy: initialVy };
    const step = (now: number) => {
      const dtScale = inertiaTimeRef.current ? Math.min(2.5, (now - inertiaTimeRef.current) / 16.67) : 1;
      inertiaTimeRef.current = now;
      // 指数空气阻尼, 让松手后平滑滑行旋转约 1.5~2.5 秒再缓缓停稳
      const damp = Math.pow(0.965, dtScale);
      const vx = inertiaVelRef.current.vx * damp;
      const vy = inertiaVelRef.current.vy * damp;
      inertiaVelRef.current = { vx, vy };

      if (Math.hypot(vx, vy) < 0.02) {
        stopInertia();
        return;
      }

      const next: RotationState = {
        x: clampTiltX(rotRef.current.x + vx * dtScale),
        y: rotRef.current.y + vy * dtScale,
      };
      if (next.x === -55 || next.x === 55) {
        inertiaVelRef.current.vx = 0;
      }
      rotRef.current = next;
      setRotation(next);
      inertiaRafRef.current = window.requestAnimationFrame(step);
    };
    inertiaTimeRef.current = 0;
    inertiaRafRef.current = window.requestAnimationFrame(step);
  };

  const handleStagePointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.button !== 0 || closing) return;
    const target = event.target as HTMLElement | null;
    if (target?.closest('button, a, input, textarea, select, [role="button"]')) return;

    // 点击在背面列表的右侧滚动条轨道上时让位于原生滚动拖拽
    const notesEl = notesScrollRef.current;
    if (notesEl && target && notesEl.contains(target) && notesEl.scrollHeight > notesEl.clientHeight) {
      const rect = notesEl.getBoundingClientRect();
      if (rect.right - event.clientX <= 16) return;
    }

    stopInertia();
    const now = performance.now();
    const startedOnCard = Boolean(cardBoundsRef.current && target && cardBoundsRef.current.contains(target));
    dragRef.current = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      lastX: event.clientX,
      lastY: event.clientY,
      samples: [{ x: event.clientX, y: event.clientY, t: now }],
      moved: false,
      startedOnCard,
    };
    event.currentTarget.setPointerCapture(event.pointerId);
  };

  const handleStagePointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    const tracker = dragRef.current;
    if (!tracker || tracker.pointerId !== event.pointerId) return;

    const dxFromStart = event.clientX - tracker.startX;
    const dyFromStart = event.clientY - tracker.startY;
    if (!tracker.moved) {
      if (Math.hypot(dxFromStart, dyFromStart) < 6) return;
      tracker.moved = true;
      setDragging(true);
      window.getSelection?.()?.removeAllRanges();
    }

    const now = performance.now();
    const dx = event.clientX - tracker.lastX;
    const dy = event.clientY - tracker.lastY;

    const deltaYDeg = dx * 0.48;
    const deltaXDeg = -dy * 0.36;
    const next: RotationState = {
      x: clampTiltX(rotRef.current.x + deltaXDeg),
      y: rotRef.current.y + deltaYDeg,
    };
    rotRef.current = next;
    setRotation(next);

    tracker.lastX = event.clientX;
    tracker.lastY = event.clientY;
    tracker.samples.push({ x: event.clientX, y: event.clientY, t: now });
    const cutoff = now - 120;
    while (tracker.samples.length > 2 && tracker.samples[1].t < cutoff) {
      tracker.samples.shift();
    }
  };

  const finishDrag = (event: ReactPointerEvent<HTMLDivElement>, cancelled = false) => {
    const tracker = dragRef.current;
    if (!tracker || tracker.pointerId !== event.pointerId) return;
    dragRef.current = null;
    setDragging(false);

    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }

    if (!tracker.moved) {
      if (!cancelled) {
        onBurstAt(event.clientX, event.clientY, tracker.startedOnCard ? 22 : 38);
      }
      return;
    }

    if (cancelled || tracker.samples.length < 2) return;
    const first = tracker.samples[0];
    const last = tracker.samples[tracker.samples.length - 1];
    const idleMs = performance.now() - last.t;
    if (idleMs > 160) return;

    const spanMs = Math.max(12, last.t - first.t);
    const vy = clampVelocity((((last.x - first.x) * 0.48) / spanMs) * 16.67 * 1.15);
    const vx = clampVelocity(((-(last.y - first.y) * 0.36) / spanMs) * 16.67 * 1.15);
    if (Math.hypot(vx, vy) >= 0.08) {
      startInertia(vx, vy);
    }
  };

  // 随旋转角度动态偏移高光与斜向反射条纹
  const glareX = 50 + Math.sin((rotation.y * Math.PI) / 180) * 38;
  const glareY = 34 - Math.sin((rotation.x * Math.PI) / 180) * 32;
  const sheenShift = Math.sin((rotation.y * Math.PI) / 180) * 18;

  return createPortal(
    <div
      ref={stageRef}
      role="dialog"
      aria-modal="true"
      aria-label={ui.dialogLabel}
      onPointerDown={handleStagePointerDown}
      onPointerMove={handleStagePointerMove}
      onPointerUp={(event) => finishDrag(event, false)}
      onPointerCancel={(event) => finishDrag(event, true)}
      className={cn(
        'fixed inset-0 z-[140] flex flex-col items-center justify-center p-4 sm:p-6 select-none touch-none',
        dragging ? 'cursor-grabbing' : 'cursor-grab',
        closing && 'pointer-events-none',
      )}
    >
      {/* 清透极光背景遮罩, 保留底层空间轮廓与折射对比度 */}
      <div
        aria-hidden
        className={cn(
          'pointer-events-none absolute inset-0 bg-[radial-gradient(circle_at_28%_22%,rgb(var(--rgb-accent)/0.2),transparent_48%),radial-gradient(circle_at_76%_72%,rgb(var(--rgb-purple)/0.2),transparent_52%),radial-gradient(circle_at_50%_48%,rgb(var(--rgb-orange)/0.12),transparent_58%)] bg-black/22 backdrop-blur-[8px] [[data-theme=light]_&]:bg-white/22',
          closing ? 'animate-fade-out' : 'animate-fade',
        )}
      />

      {/* 右上角关闭 */}
      <div className="absolute right-5 top-5 z-20 cursor-default">
        <IconButton
          label={ui.closeLabel}
          shortcut="Esc"
          size="md"
          onClick={onClose}
          className="border border-[var(--glass-border-strong)] bg-[var(--glass-surface-strong)] backdrop-blur-md"
        >
          <X className="h-4 w-4" />
        </IconButton>
      </div>

      {/* 中央 3D 亚克力纪念卡舞台 */}
      <div
        className="relative z-10 flex w-full max-w-[440px] flex-col items-center"
        style={{
          animation: closing
            ? 'dialog-out 200ms var(--ease-standard) forwards'
            : 'dialog-in 420ms var(--ease-out) both',
        }}
      >
        {/* 透视背景极光色斑 */}
        <div
          aria-hidden
          className="pointer-events-none absolute left-1/2 top-[44%] -z-10 h-72 w-80 -translate-x-1/2 -translate-y-1/2 rounded-full bg-[radial-gradient(circle_at_35%_35%,rgb(var(--rgb-accent)/0.45),rgb(var(--rgb-purple)/0.34)_48%,rgb(var(--rgb-orange)/0.24)_76%,transparent)] blur-3xl opacity-80"
        />

        <div
          ref={cardBoundsRef}
          className="h-[520px] w-full sm:h-[540px]"
          style={{ perspective: '1200px' }}
        >
          {/* 自由旋转 3D 容器 */}
          <div
            className="relative h-full w-full"
            style={{
              transformStyle: 'preserve-3d',
              transform: `rotateX(${rotation.x}deg) rotateY(${rotation.y}deg)`,
            }}
          >
            {/* 圆角厚度切片层: 纯透明无底色叠加, 避免多层白雾遮挡通透度 */}
            {ACRYLIC_SLICES_Z.map((z) => (
              <div
                key={z}
                aria-hidden
                className="pointer-events-none absolute inset-0 rounded-[28px] border border-white/22 bg-transparent [[data-theme=light]_&]:border-[rgba(145,188,255,0.38)]"
                style={{
                  transform: `translateZ(${z}px)`,
                }}
              />
            ))}

            {/* 90° 侧视无接缝四侧实体亚克力侧壁 (14px 深度, 清透冰白边缘) */}
            <div
              aria-hidden
              className="pointer-events-none absolute bottom-[28px] left-0 top-[28px] w-[14px] border-x border-white/35 bg-white/[0.06] [[data-theme=light]_&]:border-[rgba(140,185,255,0.52)] [[data-theme=light]_&]:bg-white/25"
              style={{ transform: 'translateX(-50%) rotateY(-90deg)' }}
            />
            <div
              aria-hidden
              className="pointer-events-none absolute bottom-[28px] right-0 top-[28px] w-[14px] border-x border-white/35 bg-white/[0.06] [[data-theme=light]_&]:border-[rgba(140,185,255,0.52)] [[data-theme=light]_&]:bg-white/25"
              style={{ transform: 'translateX(50%) rotateY(90deg)' }}
            />
            <div
              aria-hidden
              className="pointer-events-none absolute left-[28px] right-[28px] top-0 h-[14px] border-y border-white/40 bg-white/[0.08] [[data-theme=light]_&]:border-[rgba(140,185,255,0.55)] [[data-theme=light]_&]:bg-white/30"
              style={{ transform: 'translateY(-50%) rotateX(90deg)' }}
            />
            <div
              aria-hidden
              className="pointer-events-none absolute bottom-0 left-[28px] right-[28px] h-[14px] border-y border-white/30 bg-white/[0.05] [[data-theme=light]_&]:border-[rgba(140,185,255,0.48)] [[data-theme=light]_&]:bg-white/22"
              style={{ transform: 'translateY(50%) rotateX(-90deg)' }}
            />

            {/* 前板倒角折射高光边 */}
            <div
              aria-hidden
              className="pointer-events-none absolute inset-[1px] rounded-[27px] border border-white/45 [[data-theme=light]_&]:border-white/85"
              style={{ transform: 'translateZ(7.5px)' }}
            />

            {/* 正面: 高透光学亚克力纪念卡 (translateZ(7px)) */}
            <div
              className={cn(
                'absolute inset-0 flex flex-col justify-between overflow-hidden rounded-[28px] border border-white/40 p-6 [[data-theme=light]_&]:border-white/80',
                'bg-[linear-gradient(145deg,rgba(255,255,255,0.09)_0%,rgba(255,255,255,0.02)_48%,rgba(195,220,255,0.07)_100%)] [[data-theme=light]_&]:bg-[linear-gradient(145deg,rgba(255,255,255,0.28)_0%,rgba(244,249,255,0.1)_50%,rgba(224,238,255,0.22)_100%)]',
                'shadow-[0_26px_64px_-20px_rgba(0,0,0,0.36),inset_0_1.5px_1px_rgba(255,255,255,0.58),inset_0_-1px_1px_rgba(255,255,255,0.2)] [[data-theme=light]_&]:shadow-[0_26px_64px_-20px_rgba(32,54,108,0.18),inset_0_1.5px_1px_rgba(255,255,255,0.92),inset_0_-1px_1px_rgba(160,190,245,0.35)]',
                showingBack && 'pointer-events-none',
              )}
              style={{
                backfaceVisibility: 'hidden',
                WebkitBackfaceVisibility: 'hidden',
                transform: 'translateZ(7px)',
              }}
            >
              {/* 随旋转角扫动的亚克力镜面高光带 */}
              <div
                aria-hidden
                className="pointer-events-none absolute inset-0"
                style={{
                  background: `linear-gradient(118deg, transparent ${20 + sheenShift}%, rgba(255,255,255,0.24) ${33 + sheenShift}%, rgba(255,255,255,0.04) ${44 + sheenShift}%, transparent ${62 + sheenShift}%)`,
                }}
              />
              {/* 随旋转角变化的全息折射流光层 */}
              <div
                aria-hidden
                className="pointer-events-none absolute inset-0"
                style={{
                  background: `radial-gradient(circle at ${glareX}% ${glareY}%, rgba(255,255,255,0.3), rgb(var(--rgb-accent)/0.14) 28%, rgb(var(--rgb-purple)/0.12) 52%, transparent 72%)`,
                }}
              />
              {/* 顶部柔和极光色晕 */}
              <div
                aria-hidden
                className="pointer-events-none absolute -top-24 left-1/2 h-44 w-72 -translate-x-1/2 rounded-full bg-[conic-gradient(from_180deg,rgb(var(--rgb-accent)/0.3),rgb(var(--rgb-purple)/0.24),rgb(var(--rgb-orange)/0.2),rgb(var(--rgb-accent)/0.3))] blur-3xl opacity-70"
              />

              {/* 顶栏徽标与日期 */}
              <div className="relative flex items-center justify-between gap-2 text-[11px] font-medium tracking-[0.16em] text-fg-3">
                <span className="inline-flex items-center gap-1.5 rounded-full border border-white/25 bg-white/10 px-2.5 py-1 text-[10px] text-fg-2 backdrop-blur-sm [[data-theme=light]_&]:border-white/75 [[data-theme=light]_&]:bg-white/45">
                  <Sparkles className="h-3 w-3 text-accent" />
                  {entry.badge}
                </span>
                {entry.date && <span className="num font-mono text-fg-3">{entry.date}</span>}
              </div>

              {/* 视觉主焦点 */}
              <div className="relative my-auto flex flex-col items-center text-center">
                <div className="relative mb-5 grid h-24 w-24 place-items-center">
                  <span
                    aria-hidden
                    className="absolute inset-0 rounded-full bg-[radial-gradient(circle,rgb(var(--rgb-accent)/0.32),rgb(var(--rgb-purple)/0.16)_55%,transparent_75%)] blur-xl"
                  />
                  <Logo className="relative h-20 w-20 drop-shadow-[0_10px_22px_rgb(var(--rgb-accent)/0.35)]" />
                </div>

                <p className="text-[13px] font-medium tracking-wide text-fg-2">{entry.title}</p>
                <div className="display num mt-1 bg-[linear-gradient(125deg,rgb(var(--rgb-accent)),rgb(var(--rgb-purple)),rgb(var(--rgb-orange)))] bg-clip-text text-[54px] font-bold leading-none tracking-tight text-transparent">
                  v{version}
                </div>

                <div className="mt-3 flex flex-wrap items-center justify-center gap-2">
                  {entry.codename && <Badge tone="purple">{entry.codename}</Badge>}
                  {shortRevision && (
                    <Badge tone="neutral" className="num font-mono text-[10.5px]">
                      {ui.revisionPrefix} {shortRevision}
                    </Badge>
                  )}
                </div>

                <p className="mt-4 max-w-[320px] text-[13.5px] leading-relaxed text-fg-2">
                  {resolved.matched ? entry.tagline : ui.fallbackReleaseSummary}
                </p>
              </div>

              {/* 底栏语录 */}
              <div className="relative border-t border-white/20 pt-4 text-center [[data-theme=light]_&]:border-black/10">
                <p className="text-[12px] italic text-fg-3">{entry.quote}</p>
              </div>
            </div>

            {/* 背面: 清透亚克力更新内容 (rotateY(180deg) translateZ(7px)) */}
            <div
              className={cn(
                'absolute inset-0 flex flex-col overflow-hidden rounded-[28px] border border-white/35 [[data-theme=light]_&]:border-white/75',
                'bg-[linear-gradient(155deg,rgba(16,20,36,0.34),rgba(12,16,30,0.24))] [[data-theme=light]_&]:bg-[linear-gradient(155deg,rgba(255,255,255,0.42),rgba(238,246,255,0.28))]',
                'shadow-[0_26px_64px_-20px_rgba(0,0,0,0.36),inset_0_1.5px_1px_rgba(255,255,255,0.45)] [[data-theme=light]_&]:shadow-[0_26px_64px_-20px_rgba(32,54,108,0.18),inset_0_1.5px_1px_rgba(255,255,255,0.88)]',
                !showingBack && 'pointer-events-none',
              )}
              style={{
                backfaceVisibility: 'hidden',
                WebkitBackfaceVisibility: 'hidden',
                transform: 'rotateY(180deg) translateZ(7px)',
              }}
            >
              {/* 背面头部 */}
              <div className="flex flex-none items-center gap-3 border-b border-white/15 px-6 py-4 [[data-theme=light]_&]:border-black/10">
                <Logo className="h-8 w-8 flex-none" />
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2">
                    <span className="display num text-[17px] font-semibold text-fg">v{version}</span>
                    {entry.codename && <Badge tone="accent">{entry.codename}</Badge>}
                  </div>
                  <p className="truncate text-[11.5px] text-fg-3">
                    {resolved.matched ? entry.tagline : ui.fallbackReleaseSummary}
                  </p>
                </div>
              </div>

              {/* 内层独立滚动区 */}
              <div ref={notesScrollRef} className="scroll fade-edges min-h-0 flex-1 space-y-4 px-6 py-4">
                {entry.sections.length === 0 ? (
                  <p className="py-10 text-center text-[13px] text-fg-3">{ui.notesEmptyText}</p>
                ) : (
                  entry.sections.map((section) => (
                    <section key={section.title} className="space-y-2">
                      <div className="flex items-center gap-2">
                        <Badge tone={section.tone ?? 'accent'} dot>{section.title}</Badge>
                      </div>
                      <ul className="space-y-1.5 pl-1">
                        {section.items.map((item, idx) => (
                          <li key={idx} className="flex items-start gap-2 text-[12.5px] leading-relaxed text-fg-2">
                            <span aria-hidden className="mt-[7px] h-1.5 w-1.5 flex-none rounded-full bg-accent/75" />
                            <span>{item}</span>
                          </li>
                        ))}
                      </ul>
                    </section>
                  ))
                )}
              </div>

              {/* 背面页脚 */}
              <div className="flex flex-none items-center justify-between border-t border-white/15 px-6 py-3 text-[11px] text-fg-4 [[data-theme=light]_&]:border-black/10">
                <span className="truncate">{ui.footerCredit}</span>
                {shortRevision && <span className="num flex-none font-mono">{shortRevision}</span>}
              </div>
            </div>
          </div>
        </div>

        {/* 卡片下方悬浮操作栏 (仅保留放彩条按钮) */}
        <div className="mt-4 flex flex-wrap items-center justify-center gap-2 rounded-full border border-[var(--glass-border-strong)] bg-[var(--glass-surface-strong)] px-3 py-2 shadow-[var(--shadow-2)] backdrop-blur-xl cursor-default">
          <Button
            size="sm"
            variant="primary"
            icon={<Sparkles className="h-3.5 w-3.5" />}
            onClick={(event) => {
              onBurstAt(event.clientX, event.clientY, 44);
              onBurstCannons();
            }}
          >
            {ui.confettiButtonLabel}
          </Button>
        </div>

        <p className="mt-2.5 text-center text-[11.5px] text-fg-3">
          {ui.stageHint}
        </p>
      </div>
    </div>,
    document.body,
  );
}
