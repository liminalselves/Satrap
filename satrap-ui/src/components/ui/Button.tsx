import { ButtonHTMLAttributes, forwardRef } from 'react';
import { cn } from '@/utils/cn';

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: 'default' | 'primary' | 'subtle' | 'ghost' | 'danger';
  size?: 'sm' | 'md' | 'lg';
  // 是否启用鼠标跟随玻璃反光, 默认启用
  reflect?: boolean;
}

const Button = forwardRef<HTMLButtonElement, ButtonProps>(
  ({ className, variant = 'default', size = 'md', reflect = true, children, ...props }, forwardedRef) => {
    const sizeClasses = { sm: 'ctl-sm', md: '', lg: 'ctl-lg' };

    // 沿用新组件库 .ctl 外观, 保留旧调用方的 variant 名称
    const variantClasses = {
      default: 'ctl',
      primary: 'ctl ctl-primary',
      subtle: 'ctl ctl-ghost',
      ghost: 'ctl ctl-ghost',
      danger: 'ctl ctl-danger',
    };

    return (
      <button
        ref={forwardedRef}
        data-no-reflect={reflect ? undefined : '1'}
        className={cn(
          variantClasses[variant],
          sizeClasses[size],
          className
        )}
        {...props}
      >
        {children}
      </button>
    );
  }
);

Button.displayName = 'Button';

export { Button };
