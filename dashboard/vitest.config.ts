import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";
import tsconfigPaths from "vite-tsconfig-paths";

// Deliberately does NOT include `reactRouter()` from `@react-router/dev/vite`
// (the plugin used in vite.config.ts for dev/build). That plugin drives route
// discovery, SSR manifest generation, and type generation for the framework
// build pipeline — it is not needed to transform individual modules for unit
// tests and pulling it in here previously caused a duplicate/mismatched `vite`
// instance to be resolved (vitest 2.x vendors its own `vite@5`, while this
// project's `vite.config.ts` pipeline runs on `vite@6`), which broke
// typechecking of this very file. Bumping vitest to 3.x (peer range
// `^5 || ^6 || ^7`) lets npm dedupe to the single root `vite@6` install
// instead, resolving that skew — see CLAUDE.md-linked test report for detail.
//
// `tsconfigPaths()` resolves the `~/*` alias exactly as declared in
// tsconfig.json (kept as the single source of truth instead of a
// hand-duplicated alias map, which had drifted from `~/*` to `@/*` in the
// previous version of this file).
export default defineConfig({
  plugins: [tsconfigPaths(), react()],
  test: {
    environment: "jsdom",
    globals: false,
    setupFiles: ["./app/test/setup.ts"],
    include: ["app/**/*.test.{ts,tsx}"],
    exclude: [
      "**/node_modules/**",
      "**/e2e/**",
      "**/build/**",
      "**/dist/**",
      "**/.react-router/**",
    ],
    coverage: {
      provider: "v8",
      reporter: ["text", "json", "html"],
      include: ["app/**/*.{ts,tsx}"],
      exclude: [
        "node_modules/**",
        "e2e/**",
        "**/*.d.ts",
        "build/**",
        "dist/**",
        "**/*.config.*",
        "app/routes.ts",
        "app/root.tsx",
        "**/+types/**",
        "app/test/**",
      ],
      // Matches the org-wide targets in testing-quality.md. This is a
      // forward-looking target, not a current-state claim: the suite added
      // in this change covers a handful of high-value modules, not the
      // whole app (see the test report's "OFFENE LÜCKEN" section). Running
      // `npm run test:coverage` today will not meet these thresholds yet.
      thresholds: {
        lines: 80,
        branches: 75,
        functions: 80,
        statements: 80,
      },
    },
  },
});
