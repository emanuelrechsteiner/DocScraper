/**
 * `UsagePage` combines two independently-loading queries
 * (`useUsageSummary`, `useDailyUsage`) and derives the rate-limit bar's
 * color from the summary's usage percentage. Both hooks are mocked — no
 * real network calls happen here.
 */
import { beforeEach, describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { vi } from "vitest";
import type { DailyUsage, UsageSummary } from "~/hooks/use-parsify";

const { useUsageSummaryMock, useDailyUsageMock } = vi.hoisted(() => ({
  useUsageSummaryMock: vi.fn(),
  useDailyUsageMock: vi.fn(),
}));

vi.mock("~/hooks/use-parsify", () => ({
  useUsageSummary: useUsageSummaryMock,
  useDailyUsage: useDailyUsageMock,
}));

const { default: UsagePage } = await import("./usage");

function summary(overrides: Partial<UsageSummary> = {}): UsageSummary {
  return {
    total_requests: 0,
    total_pages: 0,
    total_errors: 0,
    rate_limit: { limit: 100, used: 0, remaining: 100 },
    ...overrides,
  };
}

describe("UsagePage", () => {
  beforeEach(() => {
    useUsageSummaryMock.mockReset();
    useDailyUsageMock.mockReset();
  });

  it("shows loading skeletons while both usage queries are pending", () => {
    useUsageSummaryMock.mockReturnValue({ data: undefined, isLoading: true });
    useDailyUsageMock.mockReturnValue({ data: undefined, isLoading: true });

    const { container } = render(<UsagePage />);

    expect(container.querySelectorAll(".animate-pulse").length).toBeGreaterThan(0);
    expect(screen.queryByText("Rate Limit Status")).not.toBeInTheDocument();
  });

  it("renders total requests and pages scraped from the summary once loaded", () => {
    useUsageSummaryMock.mockReturnValue({
      data: summary({ total_requests: 1234, total_pages: 567 }),
      isLoading: false,
    });
    useDailyUsageMock.mockReturnValue({ data: [], isLoading: false });

    render(<UsagePage />);

    expect(screen.getByText("1234")).toBeInTheDocument();
    expect(screen.getByText("567")).toBeInTheDocument();
  });

  it("reports the rate-limit usage fraction and remaining count", () => {
    useUsageSummaryMock.mockReturnValue({
      data: summary({ rate_limit: { limit: 100, used: 30, remaining: 70 } }),
      isLoading: false,
    });
    useDailyUsageMock.mockReturnValue({ data: [], isLoading: false });

    render(<UsagePage />);

    expect(screen.getByText("30 / 100 requests")).toBeInTheDocument();
    expect(screen.getByText("30%")).toBeInTheDocument();
    expect(screen.getByText("70 requests remaining this hour")).toBeInTheDocument();
  });

  it.each([
    [10, "bg-primary"],
    [75, "bg-yellow-500"],
    [95, "bg-destructive"],
  ])(
    "colors the rate-limit bar %i%% used as %s",
    (usedPct, expectedClass) => {
      useUsageSummaryMock.mockReturnValue({
        data: summary({
          rate_limit: { limit: 100, used: usedPct, remaining: 100 - usedPct },
        }),
        isLoading: false,
      });
      useDailyUsageMock.mockReturnValue({ data: [], isLoading: false });

      const { container } = render(<UsagePage />);

      const bar = container.querySelector(
        ".h-3.rounded-full.bg-muted.overflow-hidden > div"
      );
      expect(bar).toHaveClass(expectedClass);
    }
  );

  it('shows "No usage data yet" when the daily usage series is empty', () => {
    useUsageSummaryMock.mockReturnValue({ data: undefined, isLoading: false });
    useDailyUsageMock.mockReturnValue({ data: [], isLoading: false });

    render(<UsagePage />);

    expect(screen.getByText("No usage data yet")).toBeInTheDocument();
  });

  it("renders the chart (not the empty state) once daily usage data is present", () => {
    const data: DailyUsage[] = [
      { date: "2026-07-20", request_count: 12, pages_scraped: 30, errors: 0 },
    ];
    useUsageSummaryMock.mockReturnValue({ data: undefined, isLoading: false });
    useDailyUsageMock.mockReturnValue({ data, isLoading: false });

    render(<UsagePage />);

    expect(screen.queryByText("No usage data yet")).not.toBeInTheDocument();
  });
});
