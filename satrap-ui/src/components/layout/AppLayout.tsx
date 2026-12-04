import { Outlet, useLocation } from 'react-router-dom';
import { useEffect, useRef, useState, type RefObject } from 'react';
import { useScrollEdges } from '@/hooks/useScrollEdges';
import { Sidebar } from './Sidebar';
import { Header } from './Header';
import { CommandPalette } from './CommandPalette';

export function AppLayout() {
  const [menuOpen, setMenuOpen] = useState(false);
  const mainRef = useRef<HTMLElement>(null);
  const { pathname, hash } = useLocation();

  useEffect(() => {
    setMenuOpen(false);
    // 路由切换时将主滚动容器归零, 避免从长页面跳入新页停留在底部
    if (!hash) mainRef.current?.scrollTo({ top: 0 });
  }, [pathname, hash]);

  return (
    <div className="flex h-screen overflow-hidden">
      <Sidebar className="hidden md:flex" />
      {menuOpen && (
        <div className="fixed inset-0 z-[100] md:hidden">
          <button className="absolute inset-0 bg-black/40 backdrop-blur-sm animate-fade" aria-label="关闭导航菜单" onClick={() => setMenuOpen(false)} />
          <div className="relative h-full w-fit" style={{ animation: 'rise-in 360ms var(--ease-out) both' }}>
            <Sidebar forceExpanded className="surface-strong" onNavigate={() => setMenuOpen(false)} />
          </div>
        </div>
      )}
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        <Header onOpenMenu={() => setMenuOpen(true)} />
        <MainContentContainer mainRef={mainRef} />
      </div>
      <CommandPalette />
    </div>
  );
}

function MainContentContainer({ mainRef }: { mainRef: RefObject<HTMLElement> }) {
  const { pathname } = useLocation();
  useScrollEdges(mainRef, [pathname]);
  return (
    <main ref={mainRef} className="scroll fade-edges min-h-0 flex-1">
      {/* 不按 pathname 重挂载整个 Outlet, 避免 GroupLayout 等嵌套布局在切换子标签时整棵卸载重拉 */}
      <div className="mx-auto h-full w-full max-w-[1400px] px-3 py-5 md:px-6 md:py-6">
        <Outlet />
      </div>
    </main>
  );
}
