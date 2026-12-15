/* Mocked lifecycle interactions in an existing Chromium, using the existing Next webpack toolchain. */
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";

const require = createRequire(import.meta.url);
const { webpack } = require("next/dist/compiled/webpack/webpack");
const browser = process.env.CREATORLENS_TEST_CHROMIUM;
assert(browser, "Set CREATORLENS_TEST_CHROMIUM to an existing Chromium executable.");
const root = path.resolve(import.meta.dirname, "..");
const temp = await mkdtemp(path.join(tmpdir(), "creatorlens-lifecycle-"));
const served=[];
const server = createServer(async (request, response) => {
  served.push(request.url);
  if (request.url === "/bundle.js") {
    response.setHeader("Content-Type", "text/javascript");
    response.end(await readFile(path.join(temp, "bundle.js")));
  } else {
    response.end('<!doctype html><meta name="viewport" content="width=device-width"><div id="root"></div><script src="/bundle.js"></script>');
  }
});
let chromium;
let devtools;
let id=0;

async function waitFor(read, message, attempts=120) {
  for(let i=0;i<attempts;i++){
    const value=await read();
    if(value)return value;
    await delay(100);
  }
  throw new Error(message);
}

function command(method, params) {
  return new Promise((resolve,reject)=>{
    const key=++id;
    const timeout=setTimeout(()=>{
      devtools.removeEventListener("message",receive);
      reject(new Error("Browser command timed out: "+ method));
    },4000);
    function receive(event){
      const message=JSON.parse(event.data);
      if(message.id!==key)return;
      clearTimeout(timeout);
      devtools.removeEventListener("message",receive);
      if(message.error)reject(new Error(message.error.message));
      else resolve(message.result);
    }
    devtools.addEventListener("message",receive);
    devtools.send(JSON.stringify({id:key,method,params}));
  });
}

try {
  const adapters = {
    navigation: 'const router={replace:p=>history.replaceState(null,"",p),push:p=>history.pushState(null,"",p),refresh:()=>{}};exports.usePathname=()=>location.pathname;exports.useRouter=()=>router;exports.useSearchParams=()=>new URLSearchParams(location.search);',
    link: 'const React=require("react");module.exports=({children,...props})=>React.createElement("a",props,children);',
    image: 'const React=require("react");module.exports=({unoptimized,priority,...props})=>React.createElement("img",props);',
    auth: 'exports.browserAuth=()=>window.fixtureAuth;',
    loader: 'const ts=require(' + JSON.stringify(require.resolve("typescript")) + ');module.exports=source=>ts.transpileModule(source,{compilerOptions:{jsx:ts.JsxEmit.ReactJSX,module:ts.ModuleKind.ESNext,target:ts.ScriptTarget.ES2020}}).outputText;',
  };
  await Promise.all(Object.entries(adapters).map(([name, code]) => writeFile(path.join(temp, name+".cjs"), code)));
  await new Promise((resolve, reject) => {
    const compiler = webpack({
      mode: "development", devtool: false, target: "web",
      entry: path.join(import.meta.dirname, "lifecycle-browser-fixture.mjs"),
      output: { path: temp, filename: "bundle.js" },
      resolve: {
        extensions: [".tsx", ".ts", ".js", ".mjs", ".cjs", ".json"],
        modules: [path.join(root, "node_modules")],
        alias: {
          "@/lib/supabase/browser": path.join(temp, "auth.cjs"),
          "@": path.join(root, "src"),
          "next/navigation": path.join(temp, "navigation.cjs"),
          "next/link": path.join(temp, "link.cjs"),
          "next/image": path.join(temp, "image.cjs"),
        },
      },
      module: { rules: [{ test: /\.tsx?$/, exclude: /node_modules/, use: path.join(temp,"loader.cjs") }] },
      plugins: [new webpack.DefinePlugin({
        "process.env.NEXT_PUBLIC_API_BASE_URL": JSON.stringify("http://localhost:8000"),
        "process.env.NEXT_PUBLIC_STATUS_POLL_INTERVAL_MS": JSON.stringify("1000"),
        "process.env.NEXT_PUBLIC_STATUS_POLL_FAILURE_LIMIT": "undefined",
        "process.env.NEXT_PUBLIC_SEMANTIC_POLL_LIMIT": "undefined",
      })],
    });
    compiler.run((error, result) => compiler.close(() => {
      if (error || result.hasErrors()) reject(error || Error(result.toString({ all:false, errors:true })));
      else resolve();
    }));
  });
  await new Promise((resolve, reject) => server.listen(0,"127.0.0.1",resolve).once("error",reject));
  const origin = "http://127.0.0.1:" + server.address().port;
  const profile=path.join(temp,"profile");
  chromium=spawn(browser, [
    "--headless", "--disable-gpu", "--disable-background-networking", "--disable-component-update", "--disable-sync",
    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1", "--no-proxy-server", "--no-first-run",
    "--window-size=390,900", "--user-data-dir="+profile, "--remote-debugging-port=0",
    "about:blank",
  ], {stdio:"ignore",windowsHide:true});
  let launchError;
  chromium.once("error",error=>{launchError=error;});
  const port=await waitFor(async()=>{
    if(launchError)throw launchError;
    return (await readFile(path.join(profile,"DevToolsActivePort"),"utf8").catch(()=>"")).split(/\r?\n/)[0];
  },"Installed Chromium did not expose its isolated loopback test session.");
  const targets=await (await fetch("http://127.0.0.1:"+port+"/json/list")).json();
  const page=targets.find(target=>target.type==="page");
  assert(page?.webSocketDebuggerUrl,"Chromium has no test page.");
  devtools=new WebSocket(page.webSocketDebuggerUrl);
  await new Promise((resolve,reject)=>{
    const timeout=setTimeout(()=>reject(new Error("Browser test connection timed out.")),4000);
    devtools.addEventListener("open",()=>{clearTimeout(timeout);resolve();},{once:true});
    devtools.addEventListener("error",()=>{clearTimeout(timeout);reject(new Error("Browser test connection failed."));},{once:true});
  });
  const scriptErrors=[];
  devtools.addEventListener("message",event=>{
    const {method,params}=JSON.parse(event.data);
    if(method==="Runtime.exceptionThrown")
      scriptErrors.push(params.exceptionDetails.exception?.description??params.exceptionDetails.text);
  });
  await command("Runtime.enable");
  const navigation=await command("Page.navigate",{url:origin+"/workspace"});
  assert(!navigation.errorText,navigation.errorText);
  let outcome;
  try {
    outcome=await waitFor(async()=>{
      const response=await command("Runtime.evaluate",{expression:"document.querySelector('#lifecycle-result')?.textContent",returnByValue:true});
      return response.result?.value;
    },"The browser fixture did not report completion.");
  } catch(error) {
    const page=await command("Runtime.evaluate",{
      expression:"({url:location.href,text:document.body?.innerText.slice(0,600)})",returnByValue:true,
    });
    throw new Error(error.message+" "+JSON.stringify({served,scriptErrors,document:page.result?.value}));
  }
  assert.equal(outcome, "PASS", outcome);
  console.log("Chromium lifecycle passed: incident, visibility, pagination, cancellation, maintenance, ambiguous admission, terminal polling and degraded Assistant.");
} finally {
  if(devtools?.readyState===WebSocket.OPEN){
    devtools.send(JSON.stringify({id:++id,method:"Browser.close"}));
    devtools.close();
  }
  if(chromium && chromium.exitCode===null){
    await new Promise(resolve=>{
      const timeout=setTimeout(()=>{chromium.kill();resolve();},1500);
      chromium.once("exit",()=>{clearTimeout(timeout);resolve();});
    });
  }
  if (server.listening) await new Promise(resolve => server.close(resolve));
  await rm(temp,{recursive:true,force:true,maxRetries:5,retryDelay:100});
}
