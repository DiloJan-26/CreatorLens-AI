/* Real dashboard with synthetic telemetry; no production services or inference. */
import fs from 'node:fs';import os from 'node:os';import path from 'node:path';import http from 'node:http';
import assert from 'node:assert/strict';import {createRequire} from 'node:module';import {fileURLToPath} from 'node:url';
const require=createRequire(import.meta.url),root=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'..');
if(!process.env.ACCEPTANCE_PLAYWRIGHT_PACKAGE)throw Error('Set ACCEPTANCE_PLAYWRIGHT_PACKAGE to an existing local Playwright installation.');
const {chromium}=require(process.env.ACCEPTANCE_PLAYWRIGHT_PACKAGE),webpack=require('next/dist/compiled/webpack/webpack').webpack;
const temp=fs.mkdtempSync(path.join(os.tmpdir(),'creatorlens-observability-'));
const write=(name,value)=>{const file=path.join(temp,name);fs.writeFileSync(file,value);return file;};
const loader=write('loader.cjs',`const ts=require(${JSON.stringify(require.resolve('typescript'))});module.exports=s=>ts.transpileModule(s,{compilerOptions:{jsx:ts.JsxEmit.ReactJSX,module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020,esModuleInterop:true}}).outputText;`);
const account=write('account.cjs',`exports.useAccount=()=>({account:{id:window.fixture.user}});`);
const next=write('navigation.cjs',`exports.usePathname=()=>location.pathname;`);
const api=write('api.cjs',`exports.checkEngineeringLlm=async()=>{window.fixture.inference++;throw Error('No automatic inference permitted');};exports.getCostMetrics=async()=>{window.fixture.reads++;if(window.fixture.fail)throw Error('Telemetry temporarily unavailable.');return structuredClone(window.fixture.metrics);};`);
const session=write('session.cjs',`exports.getActiveProjectId=()=> 'owned-project';exports.subscribeToActiveProject=()=>()=>{};`);
const auth=write('auth.cjs',`exports.ApiError=class ApiError extends Error {};`);
const components=path.join(root,'src/components').replaceAll('\\','/');
const entry=write('entry.tsx',`
import React from 'react';import {createRoot} from 'react-dom/client';
import {CostDashboard} from '${components}/CostDashboard';
import {observabilityFixture} from '${path.join(root,'scripts/observability-fixture.mjs').replaceAll('\\','/')}';
window.fixture={metrics:observabilityFixture(),reads:0,inference:0,fail:false};
createRoot(document.getElementById('root')).render(<CostDashboard/>);
`);
await new Promise((resolve,reject)=>webpack({mode:'development',devtool:false,entry,output:{path:temp,filename:'bundle.js'},resolve:{extensions:['.tsx','.ts','.js','.mjs'],modules:[path.join(root,'node_modules'),'node_modules'],alias:{'@/lib/api':api,'@/lib/app-session':session,'@/lib/auth-transport':auth,'next/navigation':next,'react$':require.resolve('react'),'react-dom/client':require.resolve('react-dom/client'),'react/jsx-runtime':require.resolve('react/jsx-runtime')}},plugins:[new webpack.NormalModuleReplacementPlugin(/^\.\/AccountProvider$/,account)],module:{rules:[{test:/\.tsx?$/,use:loader}]}},(err,stats)=>err||stats.hasErrors()?reject(err??Error(stats.toString())):resolve()));
function cssFiles(dir){if(!fs.existsSync(dir))return [];return fs.readdirSync(dir,{withFileTypes:true}).flatMap(e=>e.isDirectory()?cssFiles(path.join(dir,e.name)):e.name.endsWith('.css')?[path.join(dir,e.name)]:[]);}
const css=cssFiles(path.join(root,'.next/static')).map(f=>fs.readFileSync(f,'utf8')).join('\n');assert(css.includes('llm-check-button'),'Build the frontend before browser acceptance.');
const server=http.createServer((req,res)=>{
 if(req.url==='/bundle.js'){res.setHeader('Content-Type','text/javascript');return res.end(fs.readFileSync(path.join(temp,'bundle.js')));}
 res.setHeader('Content-Type','text/html; charset=utf-8');res.end('<html lang="en"><head><meta charset="utf-8"/><meta name="viewport" content="width=device-width,initial-scale=1"/><style>'+css+'</style></head><body><div class="application-content" style="margin-left:0"><div id="root"></div></div><script src="/bundle.js"></script></body></html>');
});
await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));const origin='http://127.0.0.1:'+server.address().port;let browser;
try {
 browser=await chromium.launch({headless:true});const context=await browser.newContext({viewport:{width:1440,height:1050}});
 await context.route('**/*',route=>route.request().url().startsWith(origin)?route.continue():route.abort());
 const page=await context.newPage(),errors=[];page.on('pageerror',e=>errors.push(e.message));await page.goto(origin);
 await page.getByRole('heading',{name:'Latency by stage',exact:true}).waitFor();
 assert.equal(await page.evaluate(()=>window.fixture.inference),0);
 assert.equal(await page.locator('.obs-latency-table tbody tr').count(),6);
 assert.equal(await page.locator('.obs-latency-table tr').filter({hasText:'Model inference'}).locator('td').last().textContent(),'1');
 assert.equal(await page.locator('.engineering-stat').filter({hasText:'Mean model latency'}).locator('.stat-value').textContent(),'9.32 s');
 assert.equal(await page.locator('.obs-activity-day').count(),2);
 assert.equal(await page.locator('pre:visible').count(),0);
 assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
 await page.screenshot({path:path.join(temp,'observability-desktop.png'),fullPage:true});
 const inspector=page.getByRole('region',{name:'Selected run telemetry',exact:true});
 await page.getByRole('button').filter({hasText:'Metric answers'}).click();
 assert((await inspector.textContent()).includes('$0.00'));
 assert((await inspector.textContent()).includes('0 model calls'));
 await page.getByRole('button').filter({hasText:'RAG assistant'}).click();
 assert((await inspector.textContent()).includes('$0.00440590'));
 await page.getByText('Usage & provenance',{exact:true}).click();await inspector.locator('pre').waitFor({state:'visible'});
 await page.getByText('Usage & provenance',{exact:true}).click();
 const reads=await page.evaluate(()=>window.fixture.reads);
 await page.getByRole('button',{name:'Refresh telemetry',exact:true}).click();await page.waitForFunction(n=>window.fixture.reads>n,reads);
 assert.equal(await page.evaluate(()=>window.fixture.inference),0);
 await page.setViewportSize({width:390,height:844});assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
 await page.screenshot({path:path.join(temp,'observability-mobile.png'),fullPage:true});
 await page.evaluate(()=>{window.fixture.metrics.totals.estimated_cost_usd=null;window.fixture.metrics.totals.priced_subtotal_usd='0';window.fixture.metrics.totals.cost_status='unavailable';window.fixture.metrics.totals.pricing_coverage=null;window.fixture.metrics.totals.verified_pricing_coverage=null;});
 await page.getByRole('button',{name:'Refresh telemetry',exact:true}).click();
 await page.locator('.engineering-stat').filter({hasText:'Inference estimate'}).getByText('Unavailable',{exact:true}).waitFor();
 assert.equal(await page.locator('.obs-coverage-ring strong').textContent(),'\u2014');
 await page.evaluate(()=>{window.fixture.fail=true;});await page.getByRole('button',{name:'Refresh telemetry',exact:true}).click();
 await page.getByRole('alert').filter({hasText:'Telemetry temporarily unavailable.'}).waitFor();
 assert.equal(await page.locator('.obs-latency-table').count(),1,'Keep prior data on refresh failure');
 await page.evaluate(()=>{window.fixture.fail=false;window.fixture.metrics.runs=[];window.fixture.metrics.analytics={};window.fixture.metrics.totals={event_count:0,input_tokens:null,output_tokens:null,total_tokens:null,estimated_cost_usd:null};});
 await page.getByRole('button',{name:'Refresh telemetry',exact:true}).click();await page.getByText('No timing samples recorded.',{exact:true}).waitFor();
 await page.getByText('Select an operation to inspect.',{exact:true}).waitFor();
 assert.equal(await page.locator('.obs-cost-card').count(),0);
 assert.equal(await page.evaluate(()=>window.fixture.inference),0);
 assert.deepEqual(errors,[]);
 console.log('PASS: measured latency/sample counts, coverage and activity charts, run selection, precise stored cost, deterministic zero, closed provenance, refresh without inference, mobile width, unknown cost, refresh errors and empty state.');
 console.log('Screenshots: '+temp);
} finally {await browser?.close();await new Promise(resolve=>server.close(resolve));}
