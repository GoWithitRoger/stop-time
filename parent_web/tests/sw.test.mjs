import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import vm from 'node:vm';
const source = await readFile(new URL('../public/sw.js', import.meta.url), 'utf8');
const reminderSource = await readFile(new URL('../public/reminders.js', import.meta.url), 'utf8');
const now = Date.parse('2026-09-30T22:00:00Z');
const sample = { id:'a'.repeat(64),kind:'afternoon_school_departure',title:'Bus arrival',body:'The bus has left school.',observedAt:new Date(now-1000).toISOString(),expiresAt:new Date(now+60000).toISOString() };
function mount({failFirst=false}={}) {
  const listeners={},shown=[],opened=[];let attempts=0;
  class Clock extends Date {static now(){return now;}}
  const self={location:{origin:'https://arrival.example'},addEventListener:(type,fn)=>{listeners[type]=fn;},registration:{showNotification:async(title,options)=>{attempts++;if(failFirst&&attempts===1)throw new Error('synthetic failure');shown.push({title,options});}},clients:{matchAll:async()=>[],openWindow:async(url)=>opened.push(url)}};
  const context = vm.createContext({self,Date:Clock,URL,Object,Set,Promise,Number,Intl});
  context.importScripts = (path) => { assert.equal(path, '/reminders.js'); vm.runInContext(reminderSource, context); };
  vm.runInContext(source, context);
  return {shown,opened,listeners,async push(data){let promise;listeners.push({data:{json:()=>data},waitUntil(value){promise=value;}});await promise;},async click(){let promise;listeners.notificationclick({notification:{data:{url:'https://evil.example/'},close(){}},waitUntil(value){promise=value;}});await promise;}};
}
test('every received push is visible, duplicates reuse stable tag without renotifying',async()=>{
  const ui=mount();await ui.push(sample);await ui.push(sample);assert.equal(ui.shown.length,2);assert.equal(ui.shown[0].options.tag,sample.id);assert.equal(ui.shown[1].options.tag,sample.id);assert.equal(ui.shown[1].options.renotify,false);assert.equal(ui.shown[1].options.body,sample.body);assert.equal(ui.listeners.fetch,undefined);assert.doesNotMatch(source,/indexedDB|caches\./);
});
test('expired and malformed pushes show neutral visible fallback without old bus facts or untrusted content',async()=>{
  const ui=mount();await ui.push({...sample,expiresAt:new Date(now-1).toISOString()});await ui.push({...sample,body:'untrusted address',url:'https://evil.example/'});await ui.push(null);assert.equal(ui.shown.length,3);assert.match(ui.shown[0].options.body,/has expired/);for(const item of ui.shown)assert.doesNotMatch(item.options.body,/left school|untrusted|evil/);await ui.click();assert.deepEqual(ui.opened,['https://arrival.example/']);
});
test('failed show does not leave a receipt that suppresses a later attempt',async()=>{
  const ui=mount({failFirst:true});await assert.rejects(ui.push(sample),/synthetic failure/);await ui.push(sample);assert.equal(ui.shown.length,1);assert.equal(ui.shown[0].options.tag,sample.id);
});
function reminderSample({state='live',basis='movement_traffic'}={}) {
  const eta={state,basis,updatedAt:new Date(now-10000).toISOString(),expiresAt:new Date(now+30000).toISOString(),arrival:{pointAt:new Date(now+1200000).toISOString(),lowAt:new Date(now+1140000).toISOString(),highAt:new Date(now+1320000).toISOString(),target:'near_stop',provisional:state!=='live'},assumedDepartureAt:state==='conditional'?new Date(now+300000).toISOString():null};
  const context=vm.createContext({Intl,Date});vm.runInContext(reminderSource,context);
  return {...sample,kind:'afternoon_scheduled_reminder',eta,body:context.BusArrivalReminders.body('afternoon_scheduled_reminder',eta,Date.parse(sample.observedAt))};
}
test('scheduled notification presents exact ETA, Chicago clock, basis and history-only limits',async()=>{
  const ui=mount(),live=reminderSample();await ui.push(live);assert.equal(ui.shown[0].options.body,live.body);assert.match(ui.shown[0].options.body,/Afternoon pickup reminder\. ETA/);assert.match(ui.shown[0].options.body,/current bus location and traffic/);assert.match(ui.shown[0].options.body,/Updated/);
  const preliminary=reminderSample({state:'preliminary',basis:'past_trips'});await ui.push(preliminary);assert.match(ui.shown[1].options.body,/Preliminary ETA/);assert.match(ui.shown[1].options.body,/Based on past trips\. Live bus location and traffic aren’t used\./);assert.doesNotMatch(ui.shown[1].options.body,/departure|past arrival times/i);
});
test('a valid reminder with an expired ETA shows unavailable while invalid metadata cannot leak content',async()=>{
  const ui=mount(),expired=reminderSample();expired.eta.expiresAt=new Date(now-1).toISOString();const context=vm.createContext({Intl,Date});vm.runInContext(reminderSource,context);expired.body=context.BusArrivalReminders.body(expired.kind,expired.eta,Date.parse(expired.observedAt));
  await ui.push(expired);assert.match(ui.shown[0].options.body,/No current ETA/);assert.doesNotMatch(ui.shown[0].options.body,/ETA \d|current bus location/);
  const corrupt=reminderSample();corrupt.eta.address='must not display';await ui.push(corrupt);assert.equal(ui.shown[1].options.body,'Open Bus arrival for the latest update.');
  const wrongBody=reminderSample();wrongBody.body='untrusted address';await ui.push(wrongBody);assert.equal(ui.shown[2].options.body,'Open Bus arrival for the latest update.');
  const future=reminderSample();future.eta.updatedAt=new Date(now+11000).toISOString();await ui.push(future);assert.equal(ui.shown[3].options.body,'Open Bus arrival for the latest update.');
  assert.equal(ui.listeners.fetch,undefined);
});
test('observed-position notification with a 300 s lifetime shows while live and drops once expired; over 300 s is rejected',async()=>{
  const long={...sample,observedAt:new Date(now-200000).toISOString(),expiresAt:new Date(now+100000).toISOString()};
  const ui=mount();await ui.push(long);assert.match(ui.shown[0].options.body,/left school/);
  await ui.push({...long,expiresAt:new Date(now-1).toISOString()});assert.match(ui.shown[1].options.body,/has expired/);
  await ui.push({...long,observedAt:new Date(now-200000).toISOString(),expiresAt:new Date(now+101000).toISOString()});assert.doesNotMatch(ui.shown[2].options.body,/left school/);
  const r=reminderSample();await ui.push({...r,expiresAt:new Date(Date.parse(r.observedAt)+121000).toISOString()});assert.doesNotMatch(ui.shown[3].options.body,/ETA \d/);
});
