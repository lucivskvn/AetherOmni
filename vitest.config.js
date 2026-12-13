import { defineConfig } from 'vitest/config';

export default defineConfig({
  test: {
    // jsdom provides browser-like globals (document, window, localStorage)
    // needed to test DOM-manipulating functions in main.js / editor.js
    environment: 'jsdom',

    // Test file discovery
    include: ['static/js/tests/**/*.test.js'],

    // Coverage configuration — outputs LCOV for SonarCloud
    coverage: {
      provider: 'v8',
      reporter: ['lcov', 'text', 'html'],

      // Output dir: coverage/lcov.info is consumed by sonar.javascript.lcov.reportPaths
      reportsDirectory: './coverage/js',

      // Only measure coverage on production JS sources
      include: ['static/js/*.js'],

      // Exclude test files and minified bundles from coverage
      exclude: [
        'static/js/tests/**',
        'static/js/**/*.min.js',
      ],

      // Floors sit just below measured coverage (lines 74.9, funcs 71.8,
      // stmts 71.8, branches 58.2) to block regressions without churn.
      // Sources expose a module.exports test surface; the v8 provider
      // measures them directly — no eval instrumentation involved.
      thresholds: { lines: 70, functions: 68, branches: 55, statements: 70 },
    },

    // Clean globals so tests explicitly import what they need
    globals: false,
  },
});
