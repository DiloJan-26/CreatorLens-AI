/* Offline acceptance of the real Assistant page; all backend/provider APIs are mocked. */
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import http from 'node:http';
import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import {fileURLToPath} from 'node:url';
const require=createRequire(import.meta.url);
const root=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'..');
const temp=fs.mkdtempSync(path.join(os.tmpdir(),'creatorlens-chat-layout-'));
if(!process.env.ACCEPTANCE_PLAYWRIGHT_PACKAGE)throw Error('Set ACCEPTANCE_PLAYWRIGHT_PACKAGE to an existing local Playwright installation.');
const {chromium}=require(process.env.ACCEPTANCE_PLAYWRIGHT_PACKAGE);
const webpack=require('next/dist/compiled/webpack/webpack').webpack;
const write=(name,text)=>{const file=path.join(temp,name);fs.writeFileSync(file,text);return file;};
const loader=write('loader.cjs',`const ts=require(${JSON.stringify(require.resolve('typescript'))});module.exports=s=>ts.transpileModule(s,{compilerOptions:{jsx:ts.JsxEmit.ReactJSX,module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020,esModuleInterop:true}}).outputText;`);
const link=write('link.cjs',`const React=require(${JSON.stringify(require.resolve('react'))});module.exports=({children,...props})=>React.createElement('a',props,children);`);
const image=write('image.cjs',`const React=require(${JSON.stringify(require.resolve('react'))});module.exports=({unoptimized,priority,...props})=>React.createElement('img',props);`);
const account=write('account.cjs',`const refresh=async()=>{};exports.useAccount=()=>({refresh});`);
const navigation=write('navigation.cjs',`exports.useSearchParams=()=>new URLSearchParams(location.search);`);
const api=write('api.cjs',`
exports.getProject=async(project_id)=>({project_id,content_items:[
 {slot:'content_1',platform:'youtube',title:'2-Minute Neuroscience: Dopamine',creator:'Neuroscientifically Challenged'},
 {slot:'content_2',platform:'youtube',title:'Role of Dopamine in the Brain | Neurotransmitters explained',creator:'Dr. Paulien Moyaert'}]});
exports.getProjectIngestionStatus=async()=>({status:window.fixture.indexStatus});
exports.getProjectEvidenceChunks=async(project_id)=>({project_id,vector_index_status:window.fixture.indexStatus==='READY'?'ready':'pending'});
exports.getProjectUsage=async()=>{window.fixture.usageReads++;if(window.fixture.usageError)throw new window.FixtureApiError(503,'Prompt allowance unavailable.');return {analysis_state:'completed',assistant_prompt_limit:20,assistant_remaining:window.fixture.remaining};};
exports.completeAnalysis=async()=>{throw Error('Already completed analysis must not settle again.');};
exports.getChatHistory=async()=>({session_id:'saved-chat',messages:[{role:'user',content:'Earlier question'},{role:'assistant',content:'Previously saved answer.\\n\\n-\\n- Saved useful idea.'}]});
exports.streamChatResponse=async(project,request,events)=>{
 const replay=window.fixture.requests.some(item=>item.request.submission_id===request.submission_id);
 window.fixture.requests.push({project,request});events.onSession(request.session_id);
 if(!replay)window.fixture.remaining--;
 events.onSubmission(window.fixture.remaining);
 if(window.fixture.disconnect&&!replay)throw Error('Connection interrupted.');
 if(window.fixture.streamError){events.onError(new window.FixtureApiError(503,'Provider temporarily unavailable.'));events.onDisposition('failed');return;}
 if(window.fixture.structured)events.onStructuredAnswer({answer:{answer_type:'comparison',objective:'creative_quality',winner:'insufficient_evidence',confidence:0,evidence_status:'source_observations',key_reasons:['The inspected opening includes a series introduction.'],explanation:[{text:'The inspected passage introduces the neuroscience series before the subject discussion.',citation_labels:['opening-source']}],evidence:[{evidence_id:'opening',citation_label:'opening-source',slot:'content_1',platform:'youtube',source_type:'opening',start_time:.089,end_time:4.85,claim:'Authoritative stored evidence for this project/content snapshot.',excerpt:'Welcome to neuroscience. <script>window.injected=true</script> '+('Extended source passage. '.repeat(100))}],recommendations:[],limitations:['The inspected passage does not cover the whole opening.']},prompt:{name:'comparison_answer',version:'2.1.0'},fallback_used:false,warnings:[]});
 events.onToken(request.message.includes('views')?'Content 2 has more recorded views.':('A supported explanation from the available evidence. '.repeat(100)));
 if(window.fixture.multi){
  events.onToken("\\n\\n## Analysis\\n\\nThe opening establishes the series [1].\\n\\n| Metric | Value |\\n| --- | --- |\\n| Views | 90,328 |\\n\\n-\\n- Keep this useful idea.\\n\\n**Example wording**\\n\\nWhy does the same notification feel different on another day?\\n\\n<script>window.injected=true</script>");
  events.onCitations([{citation_label:'Content 1 · YouTube · transcript · 1.00s-4.85s',slot:'content_1',platform:'youtube',source_type:'transcript',start_time:1,end_time:4.85,text:'Welcome back to the neuroscience series.'}]);
 }
 events.onDisposition('complete');events.onDone();
};`);
const components=path.join(root,'src/components').replaceAll('\\','/');
const entry=write('entry.tsx',`
import React from 'react';import {createRoot} from 'react-dom/client';
import {CreatorChatPage} from '${components}/CreatorChatPage';
import {ApiError} from '@/lib/auth-transport';
import {setActiveProjectId,setChatSessionId,setComparisonObjective} from '${path.join(root,'src/lib/app-session').replaceAll('\\','/')}';
const params=new URLSearchParams(location.search);
window.FixtureApiError=ApiError;
sessionStorage.clear();setActiveProjectId('owned-comparison');setComparisonObjective('owned-comparison','creative_quality');
if(params.has('history'))setChatSessionId('owned-comparison','saved-chat');
window.fixture={remaining:params.has('zero')?0:params.has('existing')?15:5,usageReads:0,requests:[],indexStatus:params.has('pending')?'INDEXING':'READY',usageError:params.has('usageError'),streamError:params.has('streamError'),structured:params.has('structured'),disconnect:params.has('disconnect'),multi:params.has('multi')};
createRoot(document.getElementById('root')).render(<CreatorChatPage/>);
`);
await new Promise((resolve,reject)=>webpack({mode:'development',devtool:false,entry,output:{path:temp,filename:'bundle.js'},resolve:{extensions:['.tsx','.ts','.js','.mjs'],modules:[path.join(root,'node_modules'),'node_modules'],alias:{'next/link':link,'next/image':image,'next/navigation':navigation,'@/lib/api':api,'@':path.join(root,'src'),'react$':require.resolve('react'),'react-dom/client':require.resolve('react-dom/client'),'react/jsx-runtime':require.resolve('react/jsx-runtime')}},plugins:[new webpack.NormalModuleReplacementPlugin(/^\.\/AccountProvider$/,account),new webpack.DefinePlugin({'process.env.NEXT_PUBLIC_STATUS_POLL_INTERVAL_MS':'undefined','process.env.NEXT_PUBLIC_STATUS_POLL_FAILURE_LIMIT':'undefined','process.env.NEXT_PUBLIC_SEMANTIC_POLL_LIMIT':'undefined'})],module:{rules:[{test:/\.tsx?$/,use:loader}]}},(error,stats)=>error||stats.hasErrors()?reject(error??Error(stats.toString())):resolve()));
const stylesheet=path.join(root,'src/app/globals.css');
const postcss=require('postcss');
const tailwind=require('@tailwindcss/postcss');
const {css}=await postcss([tailwind({base:root})]).process(fs.readFileSync(stylesheet,'utf8'),{from:stylesheet});
const server=http.createServer((req,res)=>{if(req.url==='/bundle.js'){res.setHeader('Content-Type','text/javascript');res.end(fs.readFileSync(path.join(temp,'bundle.js')));}else if(req.url.startsWith('/Logo/')){res.setHeader('Content-Type','image/png');res.end(fs.readFileSync(path.join(root,'public/Logo/Logo.png')));}else{res.setHeader('Content-Type','text/html; charset=utf-8');res.end('<html lang="en"><head><meta charset="utf-8"/><meta name="viewport" content="width=device-width, initial-scale=1"/><style>'+css+'</style></head><body><aside class="application-rail"><strong>CreatorLens AI</strong><nav class="mt-8">AI Assistant</nav></aside><header class="workspace-header"><span>Workspace / AI Assistant</span><span>Creator account</span></header><div class="application-content"><div id="root"></div></div><script src="/bundle.js"></script></body></html>');}});
await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
const origin='http://127.0.0.1:'+server.address().port;
let browser;
try{
 browser=await chromium.launch({headless:true});const page=await browser.newPage({viewport:{width:1440,height:900}});
 const errors=[];page.on('pageerror',e=>errors.push(e.message));
 await page.route('**/*',route=>route.request().url().startsWith(origin)?route.continue():route.abort());
 async function ready(query=''){
  await page.goto(origin+'/'+query);await page.getByRole('heading',{name:'Active comparison',exact:true}).waitFor();
  if(!query.includes('usageError'))await page.getByLabel('Assistant allowance',{exact:true}).waitFor();
 }
 async function fits(){
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'No horizontal page overflow');
  assert(await page.evaluate(()=>document.documentElement.scrollHeight<=innerHeight+1),'Assistant page fits the viewport');
  const composer=await page.locator('.chat-composer').boundingBox();assert(composer.y+composer.height<=await page.evaluate(()=>innerHeight)+1,'Composer stays visible');
 }
 await ready('?existing');await page.getByText('15 prompts remaining',{exact:true}).waitFor();
 console.log('PASS: the Assistant displays 15 prompts remaining for an existing comparison with a limit of 20.');
 await ready('?zero&history');await page.getByText('0 prompts remaining',{exact:true}).waitFor();
 assert(await page.getByLabel('Ask about this comparison',{exact:true}).isDisabled());
 await page.getByText('Previously saved answer.',{exact:true}).waitFor();
 console.log('PASS: exhaustion disables the composer and preserves conversation history.');
 await ready();
 assert.equal(await page.getByRole('group',{name:'Chat objective'}).count(),0);
 assert.equal(await page.getByText('New conversation',{exact:true}).count(),0);
 assert.equal(await page.locator('.analysis-save-row').count(),0);
 assert.equal(await page.locator('.chat-top [aria-label="Assistant allowance"]').count(),1);
 assert.equal(await page.getByRole('article',{name:'Content 1',exact:true}).count(),1);
 assert.equal(await page.getByRole('article',{name:'Content 2',exact:true}).count(),1);
 assert.equal(await page.evaluate(()=>window.fixture.requests.length),0,'No generation on page load');
 const card=page.getByRole('article',{name:'Content 1',exact:true});assert.equal(await card.evaluate(el=>getComputedStyle(el).borderLeftWidth),'3px');
 for(const viewport of [{width:1440,height:900},{width:1366,height:768},{width:1024,height:768},{width:390,height:844},{width:390,height:700}]){
  await page.setViewportSize(viewport);await fits();
  const messageSize=await page.locator('.chat-messages').evaluate(el=>({height:el.clientHeight,content:el.scrollHeight}));
  if(messageSize.content>messageSize.height+1)await page.screenshot({path:path.join(temp,'chat-layout-overflow.png'),fullPage:true});
  assert(messageSize.content<=messageSize.height+1,`Welcome screen needs no inner scroll at ${viewport.width}x${viewport.height}: ${JSON.stringify(messageSize)}; screenshot ${temp}`);
  if(viewport.width===1440||viewport.width===390&&viewport.height===844)await page.screenshot({path:path.join(temp,`chat-${viewport.width}.png`),fullPage:true});
 }
 await page.setViewportSize({width:1440,height:900});
 await page.getByRole('button',{name:'Which video has more views?',exact:true}).click();
 await page.getByRole('button',{name:'Send question',exact:true}).click();await page.getByText('Content 2 has more recorded views.',{exact:true}).waitFor();
 const submitted=await page.evaluate(()=>window.fixture.requests[0].request);
 assert.equal(submitted.message,'Which video has more views?');assert.match(submitted.submission_id,/^[a-f\d-]{36}$/);assert.match(submitted.session_id,/^[a-f\d-]{36}$/);
 await page.waitForFunction(()=>window.fixture.usageReads>=2);
 assert.equal(await page.getByLabel('Assistant allowance',{exact:true}).textContent(),'4 prompts remaining');
 await page.getByLabel('Ask about this comparison',{exact:true}).fill('Explain the hook evidence');
 await page.getByRole('button',{name:'Send question',exact:true}).click();await page.getByText('3 prompts remaining',{exact:true}).waitFor();
 assert.equal(await page.locator('.chat-message.message-assistant').count(),2,'One final assistant message per request');
 assert(await page.locator('.chat-messages').evaluate(el=>el.scrollHeight>el.clientHeight),'Long replies scroll within the conversation');await fits();
 await page.screenshot({path:path.join(temp,'chat-conversation.png'),fullPage:true});
 await ready('?history');await page.getByText('Previously saved answer.',{exact:true}).waitFor();
 await page.getByRole('listitem').filter({hasText:'Saved useful idea.'}).waitFor();
 assert.equal(await page.locator('.answer-prose li:empty').count(),0);
 assert.equal(await page.evaluate(()=>window.fixture.requests.length),0);
 await ready('?pending');assert(await page.getByLabel('Ask about this comparison',{exact:true}).isEnabled());await fits();
 await ready('?usageError');await page.getByRole('alert').filter({hasText:'Prompt allowance unavailable.'}).waitFor();
 await ready('?streamError');await page.getByLabel('Ask about this comparison',{exact:true}).fill('Explain the hook evidence');await page.getByRole('button',{name:'Send question',exact:true}).click();await page.getByRole('alert').filter({hasText:'Provider temporarily unavailable.'}).waitFor();await page.waitForFunction(()=>window.fixture.usageReads>=2);await fits();
 await ready('?structured');await page.getByLabel('Ask about this comparison',{exact:true}).fill('Compare their opening hooks.');await page.getByRole('button',{name:'Send question',exact:true}).click();
 await page.getByRole('region',{name:'AI explanation'}).waitFor();
 assert.equal(await page.locator('.structured-answer').count(),1);
 assert.equal(await page.locator('.chat-source-excerpt').isVisible(),false);
 assert.equal(await page.locator('.evidence-summary').getAttribute('open'),null);
 assert.equal(await page.getByText('Not enough evidence to name a winner',{exact:true}).count(),0);
 await page.screenshot({path:path.join(temp,'chat-explanation.png'),fullPage:true});
 await page.locator('.evidence-summary>summary').click();
 assert.equal(await page.locator('.chat-source-excerpt').isVisible(),false);
 await page.locator('.chat-source>summary').click();assert(await page.locator('.chat-source-excerpt').isVisible());
 assert.equal(await page.evaluate(()=>window.injected),undefined);
 await page.locator('.evidence-summary>summary').focus();await page.keyboard.press('Enter');
 assert.equal(await page.locator('.chat-source-excerpt').isVisible(),false);
 await page.setViewportSize({width:390,height:844});await fits();
 await page.screenshot({path:path.join(temp,'chat-explanation-mobile.png'),fullPage:true});
 await ready('?disconnect');await page.getByLabel('Ask about this comparison',{exact:true}).fill('Compare views and likes.');
 await page.getByRole('button',{name:'Send question',exact:true}).click();
 await page.getByRole('button',{name:'Reconnect to response',exact:true}).click();
 await page.getByText('Previously saved answer.',{exact:true}).waitFor();
 const requests=await page.evaluate(()=>window.fixture.requests.map(item=>item.request));
 assert.equal(requests.length,2);assert.deepEqual(requests[0],requests[1]);
 await page.getByText('4 prompts remaining',{exact:true}).waitFor();
 await ready('?multi');await page.getByLabel('Ask about this comparison',{exact:true}).fill('Explain the evidence.');
 await page.getByRole('button',{name:'Send question',exact:true}).click();
 await page.getByRole('heading',{name:'Analysis',exact:true}).waitFor();
 await page.getByRole('listitem').filter({hasText:'Keep this useful idea.'}).waitFor();
 assert.equal(await page.locator('.answer-prose li:empty').count(),0);
 await page.getByRole('cell',{name:'90,328',exact:true}).waitFor();
 await page.getByText('The opening establishes the series [1].',{exact:true}).waitFor();
 await page.getByText('Why does the same notification feel different on another day?',{exact:true}).waitFor();
 const sources=page.locator('.retrieved-citations');
 assert.equal(await sources.getByText('Welcome back to the neuroscience series.',{exact:true}).isVisible(),false);
 await sources.getByText('Sources (1)',{exact:true}).click();
 await sources.getByText('Welcome back to the neuroscience series.',{exact:true}).waitFor();
 assert.doesNotMatch(await page.locator('.answer-prose').last().innerText(),/YouTube · transcript|1\.00s-4\.85s/);
 assert.equal(await page.evaluate(()=>window.injected),undefined);
 assert.deepEqual(errors,[]);
 console.log('PASS: question-led requests, inline live allowance, separated content cards, viewport fit at five sizes, no initial scrolling, long-reply scrolling, history, zero allowance, pending evidence, safe errors, answer-first structured response, expandable escaped sources, keyboard disclosure and no external requests.');
 console.log('Screenshots: '+temp);
}finally{await browser?.close();await new Promise(resolve=>server.close(resolve));}
