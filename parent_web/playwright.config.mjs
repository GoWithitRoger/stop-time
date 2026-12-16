import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './tests/browser',
  fullyParallel: false,
  workers: 1,
  use: {
    baseURL: 'http://localhost:8789',
    launchOptions: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE ? {executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE} : {},
    trace: 'retain-on-failure',
    timezoneId: 'America/Chicago',
  },
  webServer: {command:'node tests/browser/server.mjs',env:{TEST_NOW:'2026-10-01T21:00:00.000Z'},url:'http://localhost:8789',reuseExistingServer:false},
});
