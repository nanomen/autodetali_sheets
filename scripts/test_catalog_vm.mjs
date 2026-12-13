import fs from 'node:fs/promises';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import vm from 'node:vm';
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';

// This is a JS/markup test harness, not a browser or a layout engine.
// The mock only implements the DOM surface consumed by this standalone page.
const args=process.argv.slice(2);
let requestedDirectory;
for(let i=0;i<args.length;i++){
  if(args[i]==='--help'||args[i]==='-h'){
    console.log('Usage: node scripts/test_catalog_vm.mjs [--directory PATH]\nDefault: the parent of scripts/, or the working directory when stored elsewhere.');
    process.exit(0);
  }
  if(args[i]==='--directory'){
    if(!args[i+1]||args[i+1].startsWith('--'))throw Error('--directory requires a directory path');
    requestedDirectory=args[++i];
  }else if(args[i].startsWith('--directory=')){
    requestedDirectory=args[i].slice('--directory='.length);
    if(!requestedDirectory)throw Error('--directory requires a directory path');
  }else throw Error('Unknown argument: '+args[i]+'. Use --directory PATH or --help.');
}
const scriptDirectory=path.dirname(fileURLToPath(import.meta.url));
const defaultDirectory=path.basename(scriptDirectory)==='scripts'?path.dirname(scriptDirectory):process.cwd();
const dir=path.resolve(requestedDirectory??defaultDirectory);
const entry=path.join(dir,'catalog.html');
const html=await fs.readFile(entry,'utf8');
const diskData=JSON.parse(await fs.readFile(path.join(dir,'catalog.json'),'utf8'));
const scriptBlocks=[...html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script\s*>/gi)];
const embeddedBlock=scriptBlocks.find(m=>/\bid=["']catalogData["']/.test(m[1]));
assert.ok(embeddedBlock,'catalogData JSON script exists');
const embeddedJSON=embeddedBlock[2];
const embeddedData=JSON.parse(embeddedJSON);
const scripts=scriptBlocks.filter(m=>!/type=["']application\/json["']/.test(m[1])).map(m=>m[2]);

function decode(s){return String(s).replace(/&(#x[\da-f]+|#\d+|amp|lt|gt|quot|apos);/gi,(_,v)=>v[0]==='#'?String.fromCodePoint(v[1].toLowerCase()==='x'?parseInt(v.slice(2),16):Number(v.slice(1))):({amp:'&',lt:'<',gt:'>',quot:'"',apos:"'"}[v.toLowerCase()]));}
function strip(s){return decode(String(s).replace(/<[^>]*>/g,' ')).replace(/\s+/g,' ').trim();}
function attrs(s){const out={};for(const m of s.matchAll(/([^\s=/>]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g))out[m[1]]=decode(m[2]??m[3]??m[4]??'');return out;}
class MockClassList{
  constructor(owner,initial=''){this.owner=owner;this.tokens=new Set(initial.split(/\s+/).filter(Boolean));}
  add(...v){for(const x of v)this.tokens.add(x);}
  remove(...v){for(const x of v)this.tokens.delete(x);}
  contains(v){return this.tokens.has(v);}
  toggle(v,force){const yes=force===undefined?!this.contains(v):Boolean(force);if(yes)this.add(v);else this.remove(v);return yes;}
  toString(){return [...this.tokens].join(' ');}
}
class MockElement{
  constructor(doc,tagName='div',attributes={}){
    this.ownerDocument=doc;this.tagName=tagName.toUpperCase();this.attributes=attributes;
    this.id=attributes.id||'';this.value=attributes.value||'';this.checked='checked' in attributes;
    this.dataset=Object.fromEntries(Object.entries(attributes).filter(([k])=>k.startsWith('data-')).map(([k,v])=>[k.slice(5).replace(/-([a-z])/g,(_,c)=>c.toUpperCase()),v]));
    this.classList=new MockClassList(this,attributes.class||'');this.style={};this.listeners=new Map();this._html='';this._text='';this.children=[];this.files=[];this.isConnected=true;this.offsetParent={};
  }
  set innerHTML(v){this._html=String(v);this._text=null;}
  get innerHTML(){return this._html;}
  set textContent(v){this._text=String(v);this._html='';}
  get textContent(){return this._text===null?strip(this._html):this._text;}
  get options(){return [...this._html.matchAll(/<option\b([^>]*)>([\s\S]*?)<\/option>/gi)].map(m=>({value:attrs(m[1]).value??strip(m[2]),text:strip(m[2])}));}
  addEventListener(type,fn){if(!this.listeners.has(type))this.listeners.set(type,[]);this.listeners.get(type).push(fn);}
  async dispatch(type,extra={}){const event={type,target:this,currentTarget:this,preventDefault(){this.defaultPrevented=true;},...extra};for(const fn of this.listeners.get(type)||[])await fn(event);}
  click(){if(this.tagName==='A'&&this.download){const blob=this.ownerDocument.blobs.get(this.href);this.ownerDocument.downloads.push({name:this.download,href:this.href,blob});}return this.dispatch('click');}
  focus(){this.ownerDocument.activeElement=this;}
  append(el){this.children.push(el);el.isConnected=true;}
  appendChild(el){this.append(el);return el;}
  remove(){this.isConnected=false;}
  getAttribute(name){return name==='class'?this.classList.toString():this.attributes[name]??null;}
  setAttribute(name,value){this.attributes[name]=String(value);}
  closest(selector){if(selector==='[data-id]'&&this.dataset.id)return this;if(selector==='[data-detail]'&&this.dataset.detail)return this;return null;}
  querySelectorAll(selector){if(this.id==='modal'&&selector==='button,a[href],input,select')return [this.ownerDocument.getElementById('closeModal')];return [];}
}
function makeDocument(markup){
  const doc={nodes:new Map(),all:[],listeners:new Map(),downloads:[],blobs:new Map(),activeElement:null};
  doc.body=new MockElement(doc,'body');doc.activeElement=doc.body;
  doc.getElementById=id=>doc.nodes.get(id)||null;
  doc.createElement=tag=>new MockElement(doc,tag);
  doc.addEventListener=(type,fn)=>{if(!doc.listeners.has(type))doc.listeners.set(type,[]);doc.listeners.get(type).push(fn);};
  doc.dispatch=async(type,event)=>{for(const fn of doc.listeners.get(type)||[])await fn(event);};
  for(const m of markup.matchAll(/<(?!\/|!)([a-z][\w:-]*)\b([^>]*)>/gi)){
    if(m[1].toLowerCase()==='script')continue;
    const a=attrs(m[2]);if(!a.id&&!('data-tab' in a))continue;
    const node=new MockElement(doc,m[1],a);doc.all.push(node);if(node.id)doc.nodes.set(node.id,node);
  }
  const jsonEl=new MockElement(doc,'script',{id:'catalogData'});jsonEl.textContent=embeddedJSON;doc.nodes.set('catalogData',jsonEl);
  doc.querySelectorAll=selector=>{
    if(selector==='[data-tab]')return doc.all.filter(e=>'tab' in e.dataset);
    if(selector==='.tab')return doc.all.filter(e=>e.classList.contains('tab'));
    if(selector==='.panel')return doc.all.filter(e=>e.classList.contains('panel'));
    if(selector==='#calculator input')return ['pa','pb','ea','eb','oa','ob','ba','bb','rho'].map(id=>doc.nodes.get(id));
    throw Error('Mock DOM selector not implemented: '+selector);
  };
  return doc;
}
const document=makeDocument(html);
const unexpectedNetwork=[];const consoleMessages=[];
class MockURL extends URL{
  static createObjectURL(blob){const key='blob:vm-test-'+document.blobs.size;document.blobs.set(key,blob);return key;}
  static revokeObjectURL(){}
}
const sandbox={document,URL:MockURL,Blob,console:{log:(...x)=>consoleMessages.push(x),warn:(...x)=>consoleMessages.push(x),error:(...x)=>consoleMessages.push(x)},setTimeout:()=>1,clearTimeout:()=>{},fetch:(url)=>{unexpectedNetwork.push(String(url));throw Error('Unexpected network call in offline page');}};
sandbox.window=sandbox;sandbox.self=sandbox;
const context=vm.createContext(sandbox,{name:'catalog-html-js-with-mock-dom'});
const run=code=>vm.runInContext(code,context,{timeout:10000});
const json=code=>JSON.parse(run('JSON.stringify('+code+')'));
const $=id=>{const el=document.getElementById(id);assert.ok(el,'DOM node exists: '+id);return el;};
const renderedIds=()=>[...$('rows').innerHTML.matchAll(/<tr\b[^>]*\bdata-id="([^"]+)"/g)].map(m=>decode(m[1]));
const rowMarkup=(id,container='rows')=>{const re=container==='rows'?new RegExp('<tr\\b[^>]*data-id="'+id.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')+'"[^>]*>[\\s\\S]*?<\\/tr>','g'):null;if(re)return $(container).innerHTML.match(re)?.[0]||'';return [...$(container).innerHTML.matchAll(/<tr\b[^>]*>[\s\S]*?<\/tr>/g)].map(m=>m[0]).find(s=>s.includes(id))||'';};
const checks=[];
async function test(name,fn){try{const detail=await fn();checks.push({name,status:'passed',...(detail===undefined?{}:{detail})});}catch(e){checks.push({name,status:'failed',error:e.message});}}
async function set(id,value,type){if(typeof value==='boolean')$(id).checked=value;else $(id).value=String(value);await $(id).dispatch(type||(['query','opQuery','sourceQuery','pa','pb','ea','eb','oa','ob','ba','bb','rho'].includes(id)?'input':'change'));}
async function reset(){await $('reset').click();}
const countSources=()=>[...$('sourceRows').innerHTML.matchAll(/<article\b/g)].length;
const hasNumericFuel=o=>o.fuel_l_h_min!==null&&o.fuel_l_h_min!==undefined||o.fuel_l_h_max!==null&&o.fuel_l_h_max!==undefined;
const numberText=x=>Number(String(x).replace(/[\s\u00a0\u202f]/g,'').replace(',','.'));
const clone=x=>JSON.parse(JSON.stringify(x));
async function importData(value,size){const text=typeof value==='string'?value:JSON.stringify(value);$('importFile').files=[{name:'fixture.json',size:size??Buffer.byteLength(text),text:async()=>text}];await $('importFile').dispatch('change');return $('message').textContent;}
const fixture=()=>({meta:{dataset_version:'vm-fixture'},entities:[{id:'VM_E',type:'equipment',brand:'Тест',model:'Тестовая модель',category:'Тест',market:'РФ',specs:{power_consumed_kw:10,pto_rpm:[540,1000]},source_ids:['VM_S'],field_sources:{power_consumed_kw:'VM_S'}}],sources:[{id:'VM_S',title:'Тестовый документ',publisher:'Тест',url:'https://example.invalid/fixture.pdf',accessed:'2026-12-13'}],operations:[],relationships:[]});

await test('JavaScript syntax and startup',()=>{assert.ok(scripts.length>0);for(let i=0;i<scripts.length;i++)new vm.Script(scripts[i],{filename:'catalog.html.inline-'+i+'.js'}).runInContext(context,{timeout:10000});return scripts.length+' executable script(s), startup completed';});
const startupOK=checks[0].status==='passed';
if(startupOK){
await test('Embedded JSON equals catalog.json',()=>assert.deepEqual(embeddedData,diskData));
await test('Initial RF catalog rendering and statistics',()=>{const expected=diskData.entities.filter(e=>!/международн/i.test(e.market||''));assert.equal(renderedIds().length,expected.length);assert.deepEqual(new Set(renderedIds()),new Set(expected.map(e=>e.id)));assert.match($('resultCount').textContent,new RegExp(String(expected.length)));assert.match($('stats').innerHTML,new RegExp('<strong>'+diskData.entities.length+'</strong>'));assert.ok(($('stats').innerHTML.match(/class="stat"/g)||[]).length>=4);return {visible:expected.length,total:diskData.entities.length};});
await test('Initial operation and source rendering',()=>{assert.equal(($('opRows').innerHTML.match(/<tr>/g)||[]).length,diskData.operations.length);assert.equal(countSources(),diskData.sources.length);return {operations:diskData.operations.length,sources:diskData.sources.length};});
await test('Quality table renders declared groups with counts matching data',()=>{const groups=diskData.meta.quality.field_groups;assert.equal(($('qualityRows').innerHTML.match(/<tr>/g)||[]).length,groups.length);for(const g of groups){const rows=g.label.startsWith('Машины')?diskData.entities.filter(e=>e.type==='machine'):g.label.startsWith('Оборудование')?diskData.entities.filter(e=>e.type==='equipment'):g.label.startsWith('Двигатели')?diskData.entities.filter(e=>e.type==='engine'):diskData.operations;assert.equal(g.total,rows.length,g.label+' total');const filled=rows.filter(r=>g.fields.some(k=>{const v=(r.specs||r)[k];return v!==null&&v!==undefined&&v!=='';})).length;assert.equal(g.filled,filled,g.label+' filled');}assert.match($('qualitySummary').textContent,/а не всего рынка/);return groups.length+' completeness groups';});
await test('All source URLs are HTTP(S) with host and safe rendered targets',()=>{for(const s of diskData.sources){const u=new URL(s.url);assert.ok(['http:','https:'].includes(u.protocol),s.id);assert.ok(u.hostname,s.id);}const links=[...$('sourceRows').innerHTML.matchAll(/<a\b([^>]*)>/g)].map(m=>attrs(m[1]));assert.equal(links.length,diskData.sources.length);for(const a of links){assert.ok(/^https?:\/\//i.test(a.href));assert.equal(a.target,'_blank');assert.ok(a.rel.includes('noopener'));assert.ok(a.rel.includes('noreferrer'));}});
await test('Search 82.1 via input event and open/close detail',async()=>{await set('query','82.1');const known=diskData.entities.find(e=>e.type==='machine'&&e.model==='82.1');assert.ok(known);assert.ok(renderedIds().includes(known.id));const row=new MockElement(document,'tr',{'data-id':known.id});await $('rows').dispatch('click',{target:row});assert.ok($('modal').classList.contains('open'));assert.match($('detailTitle').textContent,/82\.1/);assert.match($('detailBody').innerHTML,/Первоисточники/);assert.match($('detailBody').innerHTML,/Объём ДВС/);await $('closeModal').click();assert.ok(!$('modal').classList.contains('open'));await reset();});
await test('Non-matching search renders empty-state text',async()=>{await set('query','НЕТ_ТАКОЙ_МОДЕЛИ_VM_20261213');assert.equal(renderedIds().length,0);assert.match($('rows').textContent,/Совпадений нет/);await reset();});
await test('RF filter includes and excludes international reference',async()=>{const international=diskData.entities.filter(e=>/международн/i.test(e.market||''));assert.ok(international.length>0);await set('rfOnly',false);assert.equal(renderedIds().length,diskData.entities.length);for(const e of international)assert.ok(renderedIds().includes(e.id));await set('rfOnly',true);for(const e of international)assert.ok(!renderedIds().includes(e.id));await reset();return international.map(e=>e.id);});
await test('Equipment type and consumed-power filters',async()=>{await set('type','equipment');const ids=new Set(renderedIds());const expected=diskData.entities.filter(e=>e.type==='equipment'&&!/международн/i.test(e.market||''));assert.equal(ids.size,expected.length);await set('hasPower',true);const expectedPower=expected.filter(e=>e.specs?.power_consumed_kw!=null||e.specs?.power_consumed_kw_max!=null||diskData.operations.some(o=>(o.machine_id===e.id||o.equipment_id===e.id)&&o.power_kw!=null));assert.deepEqual(new Set(renderedIds()),new Set(expectedPower.map(e=>e.id)));assert.ok(renderedIds().length>=10);await reset();return {equipment:expected.length,withPower:expectedPower.length};});
await test('Fuel filter selects only referenced numeric modes',async()=>{await set('rfOnly',false);await set('hasFuel',true);const expected=new Set(diskData.operations.filter(hasNumericFuel).flatMap(o=>[o.machine_id,o.equipment_id].filter(Boolean)));assert.deepEqual(new Set(renderedIds()),expected);await reset();});
await test('Brand/category filters use exact selected values',async()=>{const e=diskData.entities.find(e=>e.type==='machine'&&e.brand==='БЕЛАРУС');assert.ok(e);await set('brand',e.brand);await set('category',e.category);for(const id of renderedIds()){const found=diskData.entities.find(x=>x.id===id);assert.equal(found.brand,e.brand);assert.equal(found.category,e.category);}assert.ok(renderedIds().includes(e.id));await reset();});
await test('Basic-card filter and reset preserve classification',async()=>{await set('baseOnly',true);const expected=diskData.entities.filter(e=>e.detail_level==='model_index'&&!/международн/i.test(e.market||''));assert.deepEqual(new Set(renderedIds()),new Set(expected.map(e=>e.id)));assert.equal(expected.length,diskData.meta.counts.model_index_cards);await reset();assert.equal($('baseOnly').checked,false);return expected.length+' basic cards';});
await test('PTO arrays render both numeric speeds in detail',()=>{for(const id of ['TR_MACHINE_001','TR_MACHINE_062']){const e=diskData.entities.find(e=>e.id===id);if(!e)continue;assert.ok(Array.isArray(e.specs.pto_rpm));run('detail('+JSON.stringify(id)+')');const rows=[...$('detailBody').innerHTML.matchAll(/<tr>[\s\S]*?<\/tr>/g)].map(m=>m[0]);const row=rows.find(r=>r.includes('Обороты ВОМ'));assert.ok(row,id);for(const speed of e.specs.pto_rpm)assert.ok(numberTokens(strip(row)).includes(speed),id+' PTO '+speed);assert.doesNotMatch(strip(row),/\btrue\b|\bfalse\b/);}run('closeDetail()');});
await test('Upper-bound equipment power has ≤ in catalog',async()=>{await reset();for(const id of ['MFE125','MFE128','MFE129','SP-E-STRIGE2100']){assert.ok(diskData.entities.some(e=>e.id===id),id);assert.match(decode(rowMarkup(id)),/≤\s*[\d]/,id+' must visibly retain upper bound');}});
await test('Upper-bound power retained in operation table and detail',()=>{for(const id of ['MFE125','MFE128','MFE129','SP-E-STRIGE2100']){const o=diskData.operations.find(o=>o.equipment_id===id&&o.power_kw!=null);assert.ok(o,id);assert.match(decode(rowMarkup(o.id,'opRows')),/≤\s*[\d]/,o.id);run('detail('+JSON.stringify(id)+')');assert.match(decode($('detailBody').innerHTML),/≤\s*[\d]/,id);}run('closeDetail()');});
await test('Numeric-fuel operation filter and measured values',async()=>{await set('opStatus','has');const expected=diskData.operations.filter(hasNumericFuel);assert.equal(($('opRows').innerHTML.match(/<tr>/g)||[]).length,expected.length);assert.match($('opRows').textContent,/22,82/);await set('opStatus','missing');assert.equal(($('opRows').innerHTML.match(/<tr>/g)||[]).length,diskData.operations.length-expected.length);await set('opStatus','');return expected.length;});
await test('Source search OECD',async()=>{await set('sourceQuery','OECD');assert.ok(countSources()>0);const expected=diskData.sources.filter(s=>[s.title,s.publisher,s.url,s.locator].join(' ').toLowerCase().includes('oecd'));assert.equal(countSources(),expected.length);await set('sourceQuery','');});
await test('Tabs change active panel by click event',async()=>{const tab=document.all.find(e=>e.dataset.tab==='calculator');assert.ok(tab);await tab.click();assert.ok($('calculator').classList.contains('active'));assert.ok(!$('catalog').classList.contains('active'));await document.all.find(e=>e.dataset.tab==='catalog').click();assert.ok($('catalog').classList.contains('active'));});
await test('Quality tab activates and displays checks',async()=>{await document.all.find(e=>e.dataset.tab==='quality').click();assert.ok($('quality').classList.contains('active'));assert.match($('qualityChecks').textContent,/Сборщик/);await document.all.find(e=>e.dataset.tab==='catalog').click();});
await test('Calculator matches independent arithmetic in both scenarios',()=>{const a=(20/.95+5)*230/(1000*.84),b=(35/.90+10)*300/(1000*.84);assert.ok(Math.abs(numberText($('qa').textContent)-a)<.0051);assert.ok(Math.abs(numberText($('qb').textContent)-b)<.0051);return {a,b,displayedA:$('qa').textContent,displayedB:$('qb').textContent};});
await test('Changing scenario A does not change scenario B',async()=>{const b=$('qb').textContent;await set('pa',40);assert.ok(Math.abs(numberText($('qa').textContent)-(40/.95+5)*230/840)<.0051);assert.equal($('qb').textContent,b);await set('pa',20);});
await test('Zero external load requests measurement, does not claim zero fuel',async()=>{await set('pa',0);await set('oa',0);assert.equal($('qa').textContent,'Замер');assert.match($('pea').textContent,/без внешней нагрузки/);assert.match($('calcNote').textContent,/измеренный расход/);await set('pa',20);await set('oa',5);});
await test('Invalid efficiency, negative power, missing and invalid inputs rejected',async()=>{for(const [id,value] of [['ea',0],['ea',1.01],['pa',-1],['pa',''],['ba','bad'],['rho',0]]){const old=$(id).value;await set(id,value);assert.equal($('qa').textContent,'—',id+'='+value);assert.match($('pea').textContent,/Проверьте/);await set(id,old);}assert.ok(Number.isFinite(numberText($('qa').textContent)));});
await test('JSON export serializes current complete dataset',async()=>{await $('exportJson').click();const out=document.downloads.at(-1);assert.equal(out.name,'catalog.json');assert.ok(out.blob);const exported=JSON.parse(await out.blob.text());assert.deepEqual(exported,diskData);});
await test('CSV export respects current selection and includes sources',async()=>{await set('query','82.1');const selected=renderedIds();await $('exportCsv').click();const out=document.downloads.at(-1);assert.equal(out.name,'catalog_selection.csv');const text=await out.blob.text();assert.match(text,/source_urls/);for(const id of selected)assert.ok(text.includes('"'+id+'"'));assert.ok(text.includes('https://'));await reset();});
await test('Malformed JSON rejected without replacing dataset',async()=>{const before=json('data.entities.map(e=>e.id)');const msg=await importData('{broken');assert.match(msg,/Импорт не выполнен/);assert.deepEqual(json('data.entities.map(e=>e.id)'),before);});
await test('Import rejects incomplete schema, duplicate IDs and dangling entity source',async()=>{for(const f of [{wrong:1},(()=>{const f=fixture();f.entities.push(clone(f.entities[0]));return f;})(),(()=>{const f=fixture();f.entities[0].source_ids=['ABSENT'];return f;})()]){const before=json('data.entities.map(e=>e.id)');assert.match(await importData(f),/Импорт не выполнен/);assert.deepEqual(json('data.entities.map(e=>e.id)'),before);}});
await test('Import rejects non-HTTP source URL and dangling operation entity',async()=>{for(const f of [(()=>{const f=fixture();f.sources[0].url='javascript:alert(1)';return f;})(),(()=>{const f=fixture();f.operations.push({id:'VM_O',machine_id:'ABSENT',equipment_id:null});return f;})()]){const before=json('data.entities.map(e=>e.id)');assert.match(await importData(f),/Импорт не выполнен/);assert.deepEqual(json('data.entities.map(e=>e.id)'),before);}});
await test('Non-string source URL is rejected without corrupting active dataset',async()=>{const before=json('data');try{const f=fixture();f.sources[0].url=['https://example.invalid/fixture.pdf'];assert.match(await importData(f),/Импорт не выполнен/);assert.deepEqual(json('data'),before,'Rejected import must preserve the prior dataset');}finally{await importData(before);}});
await test('Non-array relationships are rejected without replacing active dataset',async()=>{const before=json('data');try{const f=fixture();f.relationships={broken:true};assert.match(await importData(f),/Импорт не выполнен/);assert.deepEqual(json('data'),before);}finally{await importData(before);}});
await test('Import rejects files larger than 40 MB',async()=>{assert.match(await importData(fixture(),40*1024*1024+1),/Импорт не выполнен/);assert.match($('message').textContent,/40 МБ/);});
await test('Valid JSON import refreshes catalog, indices, sources and counts',async()=>{await reset();assert.match(await importData(fixture()),/^Импортировано 1 карточек/);assert.deepEqual(renderedIds(),['VM_E']);assert.equal(countSources(),1);run('detail("VM_E")');assert.match($('detailBody').textContent,/540\s*\/\s*1\s*000/);run('closeDetail()');});
await test('Imported text and URL attributes are safely escaped in markup',async()=>{const f=fixture(),attack='<img src=x onerror="globalThis.PWNED=1"> & \' "';f.entities[0].brand=attack;f.entities[0].model='</span><script>globalThis.PWNED=1</script>';f.entities[0].notes=attack;f.entities[0].specs.custom=attack;f.sources[0].title=attack;f.sources[0].url='https://example.invalid/?q="&x=<tag>';assert.match(await importData(f),/^Импортировано/);for(const id of ['rows','sourceRows']){assert.doesNotMatch($(id).innerHTML,/<script\b|<img\b/i);assert.ok($(id).innerHTML.includes('&lt;'));}run('detail("VM_E")');assert.doesNotMatch($('detailBody').innerHTML,/<script\b|<img\b/i);assert.ok($('detailBody').innerHTML.includes('&quot;'));const link=attrs([...$('sourceRows').innerHTML.matchAll(/<a\b([^>]*)>/g)][0][1]);assert.equal(link.href,f.sources[0].url);assert.equal(run('typeof globalThis.PWNED'),'undefined');run('closeDetail()');});
await test('Imported quality metadata cannot inject unescaped HTML',async()=>{const before=json('data');try{const f=fixture(),attack='<img src=x onerror="globalThis.PWNED=1">';f.meta.quality={field_groups:[{label:'Test',filled:attack,total:attack}],numeric_fuel_points:attack,international_fuel_points:attack,structural_checks:{summary:'Test'}};const msg=await importData(f);if(msg.startsWith('Импорт не выполнен'))assert.deepEqual(json('data'),before);else{assert.match(msg,/^Импортировано/);for(const id of ['qualityRows','qualityChecks'])assert.doesNotMatch($(id).innerHTML,/<script\b|<img\b/i,id+' must not interpolate imported HTML');}}finally{await importData(before);}});
await test('CSV cells starting with formula characters are guarded',async()=>{const f=fixture();f.entities[0].brand='=1+1';f.entities[0].model='@SUM(1,2)';assert.match(await importData(f),/^Импортировано/);await $('exportCsv').click();const text=await document.downloads.at(-1).blob.text();assert.ok(text.includes('"\'=1+1"'));assert.ok(text.includes('"\'@SUM(1,2)"'));});
await test('Restore original data after import tests',async()=>{assert.match(await importData(diskData),/^Импортировано/);await reset();assert.equal(renderedIds().length,diskData.entities.filter(e=>!/международн/i.test(e.market||'')).length);});
await test('Approximate fuel values visibly retain a warning in every operation row',async()=>{await set('opStatus','');for(const o of diskData.operations.filter(o=>hasNumericFuel(o)&&['normative','calculated','estimated'].includes(o.fuel_status))){const row=decode(rowMarkup(o.id,'opRows'));assert.ok(row.includes(o.fuel_quality_warning),o.id+' warning');assert.match(row,/≈|≤/,o.id+' approximation or bound marker');}});
await test('Fuel upper bounds remain upper bounds instead of measured points',()=>{const bounds=diskData.operations.filter(o=>o.fuel_relation==='le');assert.ok(bounds.length>0);for(const o of bounds){const row=decode(rowMarkup(o.id,'opRows'));assert.match(row,/≤\s*[\d]/,o.id);assert.ok(row.includes('предел'),o.id+' upper-limit wording');}});
await test('Fuel status filters keep measured, calculated, estimated and normative separate',async()=>{for(const status of ['measured','calculated','estimated','normative']){await set('opStatus',status);const expected=diskData.operations.filter(o=>o.fuel_status===status);assert.equal(($('opRows').innerHTML.match(/<tr>/g)||[]).length,expected.length,status);for(const o of expected)assert.ok(rowMarkup(o.id,'opRows'),o.id);}await set('opStatus','');});
await test('Catalog shows fuel and can hide archived normative cards',async()=>{await reset();const e=diskData.entities.find(e=>e.detail_level==='normative_reference');assert.ok(e);assert.match(decode(rowMarkup(e.id)),/Ориентировочно/);assert.match(decode(rowMarkup('TR_MACHINE_018')),/Неточно — модельная оценка/);await set('hideNorms',true);assert.ok(!renderedIds().includes(e.id));assert.ok(renderedIds().includes('TR_MACHINE_018'));await reset();assert.equal($('hideNorms').checked,false);});
await test('Fuel CSV export carries precision warning, time basis and source',async()=>{await set('opStatus','normative');await $('exportModes').click();const out=document.downloads.at(-1);assert.equal(out.name,'fuel_operations.csv');const csv=await out.blob.text();assert.ok(csv.includes('Ориентировочно — норматив, не замер'));assert.ok(csv.includes('Временная база'));assert.ok(csv.includes('mintrans.gov.ru'));assert.ok(csv.includes('≈'));assert.ok(!csv.includes('SCEN_OP_'));await set('opStatus','');});
await test('No JS-level network request or external script/style dependency',()=>{assert.deepEqual(unexpectedNetwork,[]);assert.doesNotMatch(html,/<script\b[^>]*\bsrc\s*=/i);assert.doesNotMatch(html,/<link\b[^>]*\brel=["']stylesheet["'][^>]*\bhref=["']https?:/i);assert.doesNotMatch(html,/@import\s+(?:url\()?['"]?https?:/i);});
}
function numberTokens(s){return [...s.matchAll(/\d(?:[\d\u00a0\u202f ]*\d)?/g)].map(m=>Number(m[0].replace(/\s/g,'')));}
const failures=checks.filter(c=>c.status==='failed');
const report={tested_at:'2026-12-13',engine:'Node.js '+process.version+' / vm / minimal mock DOM',entry:'catalog.html',html_sha256:createHash('sha256').update(html).digest('hex'),browser_verification:false,browser_verification_reason:'Chromium executable is unavailable; Playwright browser launch could not run. These are JavaScript and generated-markup checks only.',scope:['Execute the inline application JavaScript against embedded JSON','Exercise input/click/change handlers and inspect generated markup','Check arithmetic, filtering, details, escaping, import and export'],not_verified:['Browser HTML parsing and DOM behavior beyond the mock','CSS, responsive layout, scrolling and visual appearance','Actual file:// behavior, downloads and native file picker in a browser','Browser network requests or browser-specific security behavior'],entities:diskData.entities.length,source_records:diskData.sources.length,operation_records:diskData.operations.length,numeric_fuel_modes:diskData.operations.filter(hasNumericFuel).length,passed:checks.length-failures.length,failed:failures.length,checks,unexpected_js_network_calls:unexpectedNetwork,console_messages:consoleMessages};
await fs.writeFile(path.join(dir,'validation.json'),JSON.stringify(report,null,2)+'\n');
console.log(JSON.stringify({report:path.join(dir,'validation.json'),passed:report.passed,failed:report.failed,browser_verification:false,failures},null,2));
process.exitCode=failures.length?1:0;
