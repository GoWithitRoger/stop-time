import globals from 'globals';
export default [
  { ignores: ['dist/**','node_modules/**','test-results/**','playwright-report/**'] },
  {
    files: ['**/*.js','**/*.mjs'],
    languageOptions: {ecmaVersion:2022,sourceType:'module',globals:globals.es2022},
    rules: {'no-undef':'error','no-unreachable':'error','no-dupe-args':'error','no-dupe-class-members':'error','no-dupe-keys':'error','constructor-super':'error','valid-typeof':'error'},
  },
  {files:['worker.mjs','push.mjs','snapshot.mjs'],languageOptions:{globals:globals.worker}},
  {files:['build.mjs','dev.mjs','demo/*.mjs','*.config.mjs','tests/**/*.mjs'],languageOptions:{globals:globals.node}},
  // Browser evaluation callbacks in Playwright specs execute in the page context.
  {files:['tests/browser/*.spec.mjs'],languageOptions:{globals:globals.browser}},
  {files:['public/**/*.js'],ignores:['public/sw.js'],languageOptions:{sourceType:'script',globals:globals.browser}},
  {files:['public/sw.js'],languageOptions:{sourceType:'script',globals:globals.serviceworker}},
];
