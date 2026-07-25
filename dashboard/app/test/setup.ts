/**
 * Global Vitest setup — loaded once per test file via `vitest.config.ts`'s
 * `test.setupFiles`.
 */
import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterEach, vi } from "vitest";

afterEach(() => {
  cleanup();
});

// jsdom does not implement `ResizeObserver`. Several Radix UI primitives used
// throughout `~/components/ui/*` (Select, Sidebar) and Recharts'
// `ResponsiveContainer` (via `~/components/ui/chart.tsx`) call it during
// layout measurement. Without a stub, any test that renders those components
// throws `ReferenceError: ResizeObserver is not defined` — unrelated to the
// behavior under test.
class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}
vi.stubGlobal("ResizeObserver", ResizeObserverStub);

// jsdom does not implement `window.matchMedia`. Radix's `useIsMobile`-style
// hooks and some shadcn components query it on mount.
if (!window.matchMedia) {
  window.matchMedia = vi.fn().mockImplementation((query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
}

// Radix's Select/Dropdown positioning logic calls these during pointer
// interaction; jsdom does not implement either.
if (!Element.prototype.hasPointerCapture) {
  Element.prototype.hasPointerCapture = () => false;
}
if (!Element.prototype.releasePointerCapture) {
  Element.prototype.releasePointerCapture = () => {};
}
if (!Element.prototype.scrollIntoView) {
  Element.prototype.scrollIntoView = () => {};
}
