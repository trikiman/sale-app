import assert from 'node:assert/strict'
import {test as ck} from 'node:test'
import {getStaleTypes,visibleCatalogProducts,getSourceAgeMinutes,parseSourceUpdatedAt} from './sourceVisibility.js'
const t=Date.parse('2026-12-27T16:58:24Z')
const fresh=(age=1,threshold=45)=>({exists:true,isStale:false,status:'ok',ageMinutes:age,updatedAt:new Date(t-age*60000).toISOString(),staleThresholdMinutes:threshold})
const ctx=(elapsed=0)=>({nowMs:t+elapsed,observedAtMs:t})
const set=(source,c=ctx())=>[...getStaleTypes(source,c)]
const products=[{id:'g1',type:'green'},{id:'r1',type:'red'},{id:'y1',type:'yellow'},{id:'r1',type:'green'}]
ck('all three fresh',()=>assert.deepEqual(set({green:fresh(),red:fresh(),yellow:fresh()}),[]))
ck('explicit three stale statuses/flags/missing',()=>assert.deepEqual(set({green:{...fresh(),isStale:true},red:{...fresh(),status:'stale'},yellow:{...fresh(),exists:false}}),['green','red','yellow']))
ck('missing source explicit',()=>assert.deepEqual(set({yellow:{status:'missing',exists:false,updatedAt:null,ageMinutes:null,isStale:true}}),['yellow']))
ck('all stale override legacy',()=>assert.deepEqual(set(null,{staleAll:{since:'unknown'}}),['green','red','yellow']))
ck('old map absent retains legacy',()=>assert.deepEqual(set(null),[]))
ck('partial map retains unknown legacy colors',()=>assert.deepEqual(set({green:{isStale:true}}),['green']))
ck('supplied corrupt source fail closed',()=>assert.deepEqual(set({green:null,red:{isStale:'false'},yellow:{ageMinutes:-1,isStale:false}}),['green','red','yellow']))
ck('strict equal threshold is fresh',()=>assert.deepEqual(set({green:fresh(45)}),[]))
ck('threshold expiry ticker without new API',()=>assert.deepEqual(set({green:fresh(45)},ctx(1)),['green']))
ck('explicit source threshold overrules default',()=>assert.deepEqual(set({red:fresh(12,10),yellow:fresh(12,20)}),['red']))
ck('fallback documented 45',()=>assert.deepEqual(set({green:{isStale:false,ageMinutes:46}}),['green']))
ck('old cache timestamp ages without receipt',()=>assert.deepEqual(set({yellow:fresh(1)}, {nowMs:t+46*60000}),['yellow']))
ck('cached reported age+elapsed overrides misleading merged update',()=>assert.equal(getSourceAgeMinutes(fresh(1),ctx(120000)),3))
ck('date UTC naive exact card',()=>assert.equal(parseSourceUpdatedAt('2026-12-25T20:54:30'),Date.parse('2026-12-25T20:54:30Z')))
ck('explicit timestamp offset honored',()=>assert.equal(parseSourceUpdatedAt('2026-12-25T23:54:30+03:00'),Date.parse('2026-12-25T20:54:30Z')))
ck('invalid date fields rejected',()=>{for(const x of ['2026-02-31T12:00:00','2026-01-01','2026-01-01T25:00:00','x',null])assert.equal(parseSourceUpdatedAt(x),null)})
ck('hidden source filtered even if same ID another color',()=>assert.deepEqual(visibleCatalogProducts(products,new Set(['green'])).map(p=>p.type),['red','yellow']))
ck('raw list retained for recovery; no mutation',()=>{const before=JSON.stringify(products);const visible=visibleCatalogProducts(products,new Set(['green']));assert.equal(visible[0],products[1]);assert.equal(JSON.stringify(products),before);assert.deepEqual(visibleCatalogProducts(products,new Set()),products)})
ck('empty current source remains genuinely empty',()=>assert.deepEqual(visibleCatalogProducts([],new Set()),[]))
ck('all stale raw list not shown',()=>assert.deepEqual(visibleCatalogProducts(products,new Set(['green','red','yellow'])),[]))

ck('supplied fresh flag without usable age fails closed',()=>assert.deepEqual(set({green:{isStale:false,updatedAt:'bad',ageMinutes:null},red:{status:'ok'},yellow:{isStale:false,ageMinutes:0}}),['green','red']))
ck('timestamp-only valid fresh evidence',()=>assert.deepEqual(set({green:{isStale:false,updatedAt:new Date(t-60000).toISOString()}}),[]))
ck('valid age fallback with no timestamp',()=>assert.deepEqual(set({green:{isStale:false,ageMinutes:2},red:{status:'ok',ageMinutes:2,updatedAt:'bad'}}),[]))
ck('future timestamp no usable age fails closed',()=>assert.deepEqual(set({green:{isStale:false,updatedAt:new Date(t+60000).toISOString()}}),['green']))
