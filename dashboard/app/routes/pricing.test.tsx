/**
 * `PricingPage` renders the three static plans and wires the "Upgrade"
 * button to `useCreateCheckout().mutateAsync`. Both `@clerk/react-router`'s
 * `useAuth` and `~/hooks/use-parsify` are mocked — no real network or Clerk
 * calls happen here (that is exercised separately in
 * `app/hooks/use-parsify.test.ts` and `app/lib/api-client.test.ts`).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";

const {
  useAuthMock,
  useUserMock,
  useCreateCheckoutMock,
  mutateAsyncMock,
} = vi.hoisted(() => ({
  useAuthMock: vi.fn(),
  useUserMock: vi.fn(),
  useCreateCheckoutMock: vi.fn(),
  mutateAsyncMock: vi.fn(),
}));

vi.mock("@clerk/react-router", () => ({
  useAuth: useAuthMock,
}));

vi.mock("~/hooks/use-parsify", () => ({
  useUser: useUserMock,
  useCreateCheckout: useCreateCheckoutMock,
}));

const { default: PricingPage } = await import("./pricing");

function renderPricing() {
  return render(
    <MemoryRouter>
      <PricingPage />
    </MemoryRouter>
  );
}

/** Card root for the plan whose title text is `planName` (`data-slot="card"`). */
function getPlanCard(planName: string): HTMLElement {
  const title = screen.getByText(planName, {
    selector: '[data-slot="card-title"]',
  });
  const card = title.closest('[data-slot="card"]');
  if (!card) {
    throw new Error(`Could not find a [data-slot="card"] ancestor for "${planName}"`);
  }
  return card as HTMLElement;
}

describe("PricingPage", () => {
  const originalLocation = window.location;

  beforeEach(() => {
    useAuthMock.mockReturnValue({ isSignedIn: true });
    useUserMock.mockReturnValue({ data: undefined });
    mutateAsyncMock.mockReset();
    useCreateCheckoutMock.mockReturnValue({ mutateAsync: mutateAsyncMock });

    // `handleSubscribe` navigates via `window.location.href = ...` on
    // success. jsdom's real `Location` treats that assignment as a
    // navigation attempt, logs "Not implemented: navigation", and leaves the
    // property unchanged — so asserting against it would pass or fail for
    // the wrong reason. Swapping in a plain writable object for the whole
    // suite lets a direct `location.href = ...` assignment behave like an
    // ordinary property write, matching what the component actually does.
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    delete (window as any).location;
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    (window as any).location = { href: "" };
  });

  afterEach(() => {
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    (window as any).location = originalLocation;
  });

  it("renders all three plans with their name and monthly price", () => {
    renderPricing();

    expect(screen.getByText("Free")).toBeInTheDocument();
    expect(screen.getByText("Pro")).toBeInTheDocument();
    expect(screen.getByText("Enterprise")).toBeInTheDocument();
    expect(screen.getByText("$0")).toBeInTheDocument();
    expect(screen.getByText("$49")).toBeInTheDocument();
    expect(screen.getByText("$199")).toBeInTheDocument();
  });

  it("marks the plan matching the signed-in user's tier as current and disables its button", () => {
    useUserMock.mockReturnValue({ data: { tier: "pro" } });
    renderPricing();

    const proCard = getPlanCard("Pro");
    // "Current Plan" appears twice for the matched plan: the badge callout
    // and the (disabled) button label.
    expect(within(proCard).getAllByText("Current Plan")).toHaveLength(2);
    expect(within(proCard).getByRole("button")).toBeDisabled();

    const enterpriseCard = getPlanCard("Enterprise");
    expect(within(enterpriseCard).getByRole("button")).not.toBeDisabled();
  });

  it("calls useCreateCheckout().mutateAsync with the plan's priceId when Upgrade is clicked", async () => {
    mutateAsyncMock.mockResolvedValue({
      checkout_url: "https://billing.test/session",
    });
    renderPricing();

    const proCard = getPlanCard("Pro");
    fireEvent.click(within(proCard).getByRole("button", { name: /upgrade/i }));

    await waitFor(() => expect(mutateAsyncMock).toHaveBeenCalledWith("pro"));
    await waitFor(() =>
      expect(window.location.href).toBe("https://billing.test/session")
    );
  });

  it("never calls the checkout hook for the Free plan (price === 0 short-circuits before mutateAsync)", () => {
    renderPricing();

    const freeCard = getPlanCard("Free");
    fireEvent.click(within(freeCard).getByRole("button"));

    expect(mutateAsyncMock).not.toHaveBeenCalled();
  });

  describe("when the visitor is signed out", () => {
    beforeEach(() => {
      useAuthMock.mockReturnValue({ isSignedIn: false });
    });

    it("redirects to /sign-in instead of starting checkout when an upgrade button is clicked", () => {
      renderPricing();

      const proCard = getPlanCard("Pro");
      fireEvent.click(within(proCard).getByRole("button", { name: /upgrade/i }));

      expect(window.location.href).toBe("/sign-in");
      expect(mutateAsyncMock).not.toHaveBeenCalled();
    });
  });
});
