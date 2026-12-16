import { test, expect } from '@playwright/test';
import { execFileSync } from 'node:child_process';
const NOW=Date.parse('2026-10-01T21:00:00.000Z');
test.beforeEach(async({page})=>{await page.clock.setFixedTime(new Date(NOW));});
const code='synthetic-browser-code';
const publisher='synthetic-browser-publisher-secret-not-a-real-credential';
async function publish(request, scenario='insufficient_latest') {
  const body=JSON.parse(execFileSync('python3',['tests/synthetic_eta.py',new Date(NOW).toISOString(),scenario],{encoding:'utf8'}));
  const response=await request.post('/api/publish',{headers:{Authorization:`Bearer ${publisher}`},data:body});
  expect(response.status()).toBe(204);
  return body;
}
async function signIn(page) {
  await page.goto('/');
  await expect(page.locator('#login-view')).toBeVisible();
  await page.locator('#access-code').fill(code);
  await page.getByRole('button',{name:'Continue',exact:true}).click();
  await expect(page.locator('#arrival-view')).toBeVisible();
}
test('built Worker, migrated SQLite, producer projection and browser form work together',async({page,request})=>{
  expect((await request.get('/api/status')).status()).toBe(401);
  const snapshot=await publish(request);
  await signIn(page);
  await expect(page.locator('#estimate-heading')).toHaveText('Estimated arrival at bus stop');
  await expect(page.locator('#estimate-time')).toContainText(/\d+:\d{2}/);
  await expect(page.locator('#basis-line')).toContainText('traffic');
  const response=await page.request.get('/api/status');
  expect((await response.json()).trips.fromSchool.arrival.pointAt).toBe(snapshot.trips.fromSchool.arrival.pointAt);
  await page.reload();
  await expect(page.locator('#arrival-view')).toBeVisible();
  await expect(page.locator('#alerts-settings')).toBeHidden();
  await page.locator('.help summary').click();await page.locator('#signout').click();
  await expect(page.locator('#login-view')).toBeVisible();
  await page.reload();
  await expect(page.locator('#arrival-view')).toBeHidden();
  expect((await page.request.get('/api/status')).status()).toBe(401);
});
test('late successful refresh cannot reveal arrival after signout',async({page,request})=>{
  await publish(request);await signIn(page);
  let release,captured;
  const capturedPromise=new Promise(resolve=>{captured=resolve;});
  const releasePromise=new Promise(resolve=>{release=resolve;});
  await page.route('**/api/status',async route=>{
    const response=await route.fetch();captured();await releasePromise;await route.fulfill({response});
  });
  await page.evaluate(()=>document.dispatchEvent(new Event('visibilitychange')));
  await capturedPromise;
  await page.locator('.help summary').click();await page.locator('#signout').click();
  await expect(page.locator('#login-view')).toBeVisible();
  const finished=page.waitForResponse(response=>response.url().endsWith('/api/status'));
  release();await finished;
  await expect(page.locator('#arrival-view')).toBeHidden();
});
test('mobile view has no horizontal overflow and alert dismissal preserves estimate',async({page,request})=>{
  await page.setViewportSize({width:375,height:812});
  await publish(request,'missing_traffic');await signIn(page);
  await expect(page.locator('#estimate-time')).toContainText(/\d+:\d{2}/);
  const before=await page.locator('#estimate-time').innerText();
  await page.locator('#alerts-toggle').click();await page.locator('#alerts-toggle').click();
  await expect(page.locator('#alerts-settings')).toBeHidden();
  expect(await page.locator('#estimate-time').innerText()).toBe(before);
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth)).toBe(true);
  await expect(page.locator('.help summary')).toBeVisible();
  await expect(page.locator('.help-body')).toContainText('GPS');
  await expect(page.locator('#contact-line')).toContainText('Email Test Parent at parent@example.com');
  await expect(page.locator('#contact-line a')).toHaveAttribute('href', /^mailto:parent@example\.com/);
});
test('demo on_the_way scenario shows a healthy live trip without a stopped notice at 375 px',async({page,request})=>{
  const body=JSON.parse(execFileSync('python3',['demo/demo_snapshot.py',new Date(NOW).toISOString(),'on_the_way'],{encoding:'utf8'}));
  expect(body.trips.fromSchool.collectorHealth.state).toBe('healthy');
  expect((await request.post('/api/publish',{headers:{Authorization:`Bearer ${publisher}`},data:body})).status()).toBe(204);
  await page.setViewportSize({width:375,height:812});
  await signIn(page);
  await expect(page.locator('#estimate-time')).toContainText(/\d+:\d{2}/);
  await expect(page.getByText('In 12 min')).toBeVisible();
  await expect(page.locator('#basis-line')).toContainText('traffic');
  await expect(page.locator('#collector-notice')).toBeHidden();
  await expect(page.locator('#progress-bus')).toBeVisible();
  await expect(page.locator('#progress-caption')).toHaveText('On the way');
  await expect(page.locator('body')).not.toContainText(/Live updates (have stopped|are paused)|Updates paused/);
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth)).toBe(true);
});
