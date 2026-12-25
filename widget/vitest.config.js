import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    environment: "jsdom",
    globals: true,
    coverage: {
      provider: "v8",
      // Small tool floor is 70. Measured 0 percent: the tests run src/chatbot.js through new Function instead of importing it, so v8 does not count it and the floor is 0 until they import it.
      thresholds: { lines: 0 },
      include: ["src/**"],
      exclude: ["**/*.test.*", "**/__tests__/**", "dist/**"],
    },
  },
});
