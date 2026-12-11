import type { ReactNode } from 'react';
import { cn } from '@/utils/cn';

export interface CollapseProps {
  /** 是否展开显示 */
  open: boolean;
  children: ReactNode;
  className?: string;
  innerClassName?: string;
}

/** 基于 CSS Grid 的双向平滑收拉折叠容器 */
export function Collapse({ open, children, className, innerClassName }: CollapseProps) {
  return (
    <div
      data-open={open ? '1' : '0'}
      aria-hidden={!open}
      className={cn('collapse-grid', className)}
    >
      <div className={cn('collapse-inner', innerClassName)}>{children}</div>
    </div>
  );
}
