import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import {readFile} from 'node:fs/promises';
const source=await readFile(new URL('../public/alerts.js',import.meta.url),'utf8');
const kinds=['afternoon_school_departure','morning_previous_stop_arrival','morning_previous_stop_departure'];
const reminders=['morning_scheduled_reminder','afternoon_scheduled_reminder'];
const flush=()=>new Promise((resolve)=>setImmediate(resolve));
async function mount({permission='granted',iOS=false,existing=false,serverOffFails=false,configFails=false,modern=false,savedPreferences={}}={}){
  const ids=['alerts-permission','alerts-toggle','alerts-settings','alerts-status','alerts-enable','alerts-save','alerts-test','alerts-disable','alerts-intro','alerts-availability','alerts-install',...kinds,...reminders];
  const elements=Object.fromEntries(ids.map((id)=>[id,{hidden:false,checked:false,disabled:false,textContent:'',listeners:{},addEventListener(name,fn){this.listeners[name]=fn;},setAttribute(){}}]));elements['alerts-settings'].hidden=true;
  const calls=[];let permissions=0,subscribes=0,unsubscribes=0,updates=0;
  const subscription={endpoint:'https://fcm.googleapis.com/fcm/send/synthetic',toJSON:()=>({endpoint:'synthetic'}),unsubscribe:async()=>{unsubscribes++;return true;}};
  const register={async update(){updates++;},pushManager:{getSubscription:async()=>existing?subscription:null,subscribe:async()=>{subscribes++;return subscription;}}};
  const navigator={userAgent:iOS?'iPhone':'Android Chrome',serviceWorker:{register:async()=>register}};
  const window={PushManager:function(){},Notification:{},matchMedia:()=>({matches:false})};
  const fetch=async(path,options)=>{calls.push({path,options});if(path==='/api/push/config'&&configFails)throw Error('synthetic offline');if(options.method==='DELETE'&&serverOffFails)throw Error('synthetic offline');const data=path==='/api/push/config'?{available:true,publicKey:'B'.repeat(87),alertAvailability:{[kinds[0]]:true,[kinds[1]]:false,[kinds[2]]:false,...(modern?Object.fromEntries(reminders.map((kind)=>[kind,true])):{})}}:path==='/api/push/lookup'?{subscribed:true,preferences:{[kinds[0]]:true,[kinds[1]]:false,[kinds[2]]:false,...savedPreferences}}:{subscribed:true,status:'sent'};return {status:200,ok:true,json:async()=>data};};
  const document={visibilityState:'visible',listeners:{},getElementById:(id)=>elements[id],dispatchEvent(){},addEventListener(name,fn){this.listeners[name]=fn;}};
  vm.runInNewContext(source,{document,navigator,window,Notification:{permission,requestPermission:()=>{permissions++;return Promise.resolve(permission);}},fetch,Promise,Object,Uint8Array,atob,AbortSignal,Error,Event});await flush();
  return {elements,calls,get permissions(){return permissions;},get subscribes(){return subscribes;},get unsubscribes(){return unsubscribes;},get updates(){return updates;},async resume(){document.listeners.visibilitychange();await flush();},async open(){elements['alerts-toggle'].listeners.click();await flush();},async enable(){const action=elements['alerts-enable'].listeners.click();assert.equal(permissions,1,'permission is requested in the click before awaiting');await action;},choose(kind=kinds[0]){elements[kind].checked=true;elements[kind].listeners.change();}};
}
test('alerts are off by default; load/settings reads never request permission or enroll',async()=>{
  const ui=await mount();assert.equal(ui.permissions,0);assert.equal(ui.calls.length,0);for(const kind of [...kinds,...reminders])assert.equal(ui.elements[kind].checked,false);await ui.open();assert.equal(ui.permissions,0);assert.equal(ui.subscribes,0);assert.equal(ui.calls.some((call)=>call.path==='/api/push/subscription'),false);assert.equal(ui.elements[kinds[1]].disabled,true);for(const kind of reminders)assert.equal(ui.elements[kind].disabled,true);assert.match(ui.elements['alerts-availability'].textContent,/stop alerts aren’t available yet/);assert.equal(ui.elements['alerts-enable'].disabled,true);
});
test('explicit selected enable preserves the permission gesture and Save remains usable after busy reset',async()=>{
  const ui=await mount();await ui.open();ui.choose();assert.equal(ui.elements['alerts-enable'].disabled,false);await ui.enable();assert.equal(ui.subscribes,1);assert.equal(ui.elements['alerts-save'].hidden,false);assert.equal(ui.elements['alerts-save'].disabled,false);const call=ui.calls.find((call)=>call.path==='/api/push/subscription');assert.equal(call.options.cache,'no-store');assert.equal(call.options.credentials,'same-origin');assert.deepEqual(JSON.parse(call.options.body).preferences,{afternoon_school_departure:true,morning_previous_stop_arrival:false,morning_previous_stop_departure:false});
});
test('permission denial creates no subscription and iOS browser shows HomeScreen instructions',async()=>{
  const denied=await mount({permission:'denied'});await denied.open();denied.choose();await denied.enable();assert.equal(denied.subscribes,0);assert.match(denied.elements['alerts-status'].textContent,/not granted/);const iPhone=await mount({iOS:true});await iPhone.open();iPhone.choose();assert.equal(iPhone.elements['alerts-enable'].disabled,true);assert.equal(iPhone.elements['alerts-install'].hidden,false);assert.equal(iPhone.permissions,0);
});
test('local Turn off works when backend or config is unavailable',async()=>{
  const ui=await mount({existing:true,serverOffFails:true});await ui.open();assert.equal(ui.elements['alerts-disable'].hidden,false);await ui.elements['alerts-disable'].listeners.click();assert.equal(ui.unsubscribes,1);assert.match(ui.elements['alerts-status'].textContent,/off on this device/);assert.equal(ui.elements['alerts-enable'].hidden,false);const offline=await mount({existing:true,configFails:true});await offline.open();assert.equal(offline.elements['alerts-disable'].hidden,false);
});
test('new scheduled choices are off until selected and save existing device choices without asking permission',async()=>{
  const fresh=await mount({modern:true});await fresh.open();for(const kind of reminders){assert.equal(fresh.elements[kind].checked,false);assert.equal(fresh.elements[kind].disabled,false);}assert.equal(fresh.permissions,0);assert.equal(fresh.subscribes,0);
  const existing=await mount({modern:true,existing:true,savedPreferences:{[reminders[0]]:true,[reminders[1]]:false}});await existing.open();assert.equal(existing.elements[kinds[0]].checked,true);assert.equal(existing.elements[reminders[0]].checked,true);assert.equal(existing.elements[reminders[1]].checked,false);existing.choose(reminders[1]);await existing.elements['alerts-save'].listeners.click();
  assert.equal(existing.permissions,0);assert.equal(existing.subscribes,0);const saved=JSON.parse(existing.calls.find((call)=>call.path==='/api/push/subscription').options.body).preferences;assert.equal(saved[kinds[0]],true);assert.equal(saved[reminders[0]],true);assert.equal(saved[reminders[1]],true);
});
test('resume checks for a service worker update without enrolling or forcing a page reload',async()=>{
  const ui=await mount({modern:true});assert.equal(ui.updates,0);await ui.resume();assert.equal(ui.updates,1);assert.equal(ui.permissions,0);assert.equal(ui.subscribes,0);assert.equal(ui.calls.length,0);assert.doesNotMatch(source,/location\.reload|window\.location\s*=/);
});
