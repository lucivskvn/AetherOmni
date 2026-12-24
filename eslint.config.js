// Browser/runtime globals shared by the script-scope static sources and the
// module-scope test harness. Test files exercise the same DOM surface, so the
// parity set is identical plus the vitest harness bindings below.
const browserGlobals = {
  window: "readonly",
  document: "readonly",
  console: "readonly",
  fetch: "readonly",
  setTimeout: "readonly",
  clearTimeout: "readonly",
  setInterval: "readonly",
  clearInterval: "readonly",
  alert: "readonly",
  confirm: "readonly",
  prompt: "readonly",
  location: "readonly",
  history: "readonly",
  navigator: "readonly",
  localStorage: "readonly",
  sessionStorage: "readonly",
  FormData: "readonly",
  URL: "readonly",
  URLSearchParams: "readonly",
  Blob: "readonly",
  FileReader: "readonly",
  AbortController: "readonly",
  crypto: "readonly",
  SubtleCrypto: "readonly",
  TextEncoder: "readonly",
  TextDecoder: "readonly",
  Response: "readonly",
  Request: "readonly",
  Headers: "readonly",
  globalThis: "readonly",
  Event: "readonly",
  CustomEvent: "readonly",
  MutationObserver: "readonly",
  IntersectionObserver: "readonly",
  HTMLElement: "readonly",
  HTMLInputElement: "readonly",
  HTMLTextAreaElement: "readonly",
  HTMLSelectElement: "readonly",
  HTMLFormElement: "readonly",
  bootstrap: "readonly",
  lucide: "readonly",
  setFormSubmitLoadingState: "readonly",
  Chart: "readonly",
  supabase: "readonly",
  DataTransfer: "readonly",
  module: "readonly",
};

export default [
  {
    ignores: ["coverage/**", "node_modules/**", "static/vendor/**"],
  },
  {
    files: ["static/js/**/*.js"],
    languageOptions: {
      ecmaVersion: "latest",
      sourceType: "script",
      globals: { ...browserGlobals },
    },
    rules: {
      "complexity": ["error", { max: 15 }],
      "no-unused-vars": ["warn", { argsIgnorePattern: "^_", varsIgnorePattern: "^_" }],
      "no-undef": "error",
      "no-eval": "error",
      "no-implied-eval": "error",
      "no-duplicate-case": "error",
      "no-unreachable": "error",
      "eqeqeq": ["warn", "smart"],
      "curly": ["warn", "multi-line"],
    },
  },
  {
    files: ["tests/js/**/*.js"],
    languageOptions: {
      ecmaVersion: "latest",
      sourceType: "module",
      globals: {
        ...browserGlobals,
        // Vitest harness bindings plus the additional DOM constructors the
        // tests exercise (synthesized events, files, abort probes).
        describe: "readonly",
        it: "readonly",
        expect: "readonly",
        beforeEach: "readonly",
        afterEach: "readonly",
        beforeAll: "readonly",
        afterAll: "readonly",
        vi: "readonly",
        AbortSignal: "readonly",
        File: "readonly",
        KeyboardEvent: "readonly",
        MouseEvent: "readonly",
        FocusEvent: "readonly",
        structuredClone: "readonly",
        HTMLCanvasElement: "readonly",
        Storage: "readonly",
        DOMException: "readonly",
      },
    },
    rules: {
      "no-eval": "off",
      // Scanner parity: SonarCloud's S1128/S1481 unused-symbol findings grew
      // invisible to the local gate because the flat config never carried
      // rules into the test scope. Both rules verified clean against the
      // current suite before enabling.
      "no-unused-vars": ["error", { argsIgnorePattern: "^_", varsIgnorePattern: "^_" }],
      "no-undef": "error",
    },
  },
];
