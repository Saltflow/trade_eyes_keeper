/* Native Chromium CDP check; no packages, server, or remote resources. */
const fs = require('node:fs/promises');
const path = require('node:path');
const {pathToFileURL} = require('node:url');
const {spawn} = require('node:child_process');
const root = __dirname;
const executable = process.env.ARCHITECTURE_BROWSER || 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe';
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
let browser, socket, profile;
const results = {browser: '', url: '', offline: true, checks: [], consoleErrors: [], exceptions: [], requests: [], labelOverflow: []};
const pending = new Map();
let nextId = 0;
function call(method, params = {}) {
  const id = ++nextId;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { pending.delete(id); reject(new Error('CDP timeout: '+method)); }, 20000);
    pending.set(id, {resolve: value => {clearTimeout(timer); resolve(value);}, reject: error => {clearTimeout(timer); reject(error);}});
    socket.send(JSON.stringify({id, method, params}));
  });
}
async function evaluate(expression) {
  const r = await call('Runtime.evaluate', {expression, returnByValue:true, awaitPromise:true});
  if(r.exceptionDetails) throw new Error(JSON.stringify(r.exceptionDetails));
  return r.result.value;
}
function check(name, passed, detail) {
  results.checks.push({name, passed:!!passed, detail});
  if(!passed) throw new Error(name+': '+JSON.stringify(detail));
}
async function frame() { await evaluate('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))'); }
async function click(selector) {
  const p = await evaluate(`(()=>{const e=document.querySelector(${JSON.stringify(selector)});const r=e.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2}})()`);
  await call('Input.dispatchMouseEvent', {type:'mousePressed',...p,button:'left',clickCount:1});
  await call('Input.dispatchMouseEvent', {type:'mouseReleased',...p,button:'left',clickCount:1});
  await frame();
}
(async()=>{
  try {
    profile = await fs.mkdtemp(path.join(root,'.render-profile-'));
    browser = spawn(executable, ['--headless=new','--no-sandbox','--disable-gpu','--disable-background-networking','--no-first-run','--no-default-browser-check','--disable-extensions','--disable-sync','--remote-debugging-port=0','--remote-allow-origins=*',`--user-data-dir=${profile}`,'about:blank'], {windowsHide:true,stdio:['ignore','ignore','pipe']});
    browser.stderr.on('data',chunk=>{results.browserDiagnostics=(results.browserDiagnostics||'')+chunk.toString();});
    let port;
    for(let i=0;i<100;i++) {try {port=(await fs.readFile(path.join(profile,'DevToolsActivePort'),'utf8')).split('\n')[0];break;}catch{await sleep(100);}}
    if(!port) throw new Error('Chromium did not expose DevToolsActivePort');
    const info = await (await fetch(`http://127.0.0.1:${port}/json/version`)).json();
    results.browser = info.Browser;
    const pages = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
    socket = new WebSocket(pages.find(p=>p.type==='page').webSocketDebuggerUrl);
    await new Promise((resolve,reject)=>{socket.addEventListener('open',resolve,{once:true});socket.addEventListener('error',reject,{once:true});});
    socket.addEventListener('message', e=>{
      const msg=JSON.parse(e.data);
      if(msg.id) {const p=pending.get(msg.id);if(p){pending.delete(msg.id);msg.error?p.reject(new Error(JSON.stringify(msg.error))):p.resolve(msg.result);}return;}
      if(msg.method==='Runtime.exceptionThrown') results.exceptions.push(msg.params.exceptionDetails);
      if(msg.method==='Runtime.consoleAPICalled' && msg.params.type==='error') results.consoleErrors.push(msg.params.args.map(a=>a.value||a.description));
      if(msg.method==='Log.entryAdded' && msg.params.entry.level==='error') results.consoleErrors.push(msg.params.entry.text);
      if(msg.method==='Network.requestWillBeSent') results.requests.push(msg.params.request.url);
    });
    console.log('CDP connected');
    await call('Runtime.enable');await call('Page.enable');await call('Log.enable');await call('Network.enable');
    await call('Network.emulateNetworkConditions',{offline:true,latency:0,downloadThroughput:0,uploadThroughput:0});
    await call('Network.setBlockedURLs',{urls:['http://*','https://*','ws://*','wss://*']});
    await call('Emulation.setDeviceMetricsOverride',{width:1680,height:1080,deviceScaleFactor:1,mobile:false});
    results.url=pathToFileURL(path.join(root,'current-state.html')).href;
    await call('Page.navigate',{url:results.url});
    for(let i=0;i<80;i++){if(await evaluate('document.readyState === "complete" && !!document.querySelector(".node")'))break;await sleep(50);}
    await frame();
    check('Offline file opened',await evaluate('document.querySelectorAll(".tab").length === 9'));
    const ids=await evaluate('DATA.views.map(v=>v.id)');let nodeClicks=0;
    for(const id of ids){
      await click(`.tab[data-id="${id}"]`);
      check('View: '+id,await evaluate(`current.id===${JSON.stringify(id)} && document.querySelectorAll('.node').length===current.rows.reduce((n,r)=>n+r.nodes.length,0)`));
      const nodes=await evaluate('Object.keys(positions)');
      for(const node of nodes){await click(`.node[data-node="${node}"]`);const state=await evaluate(`({selected, title:document.querySelector('#details h3').textContent, expected:DATA.nodes[${JSON.stringify(node)}].title, paths:document.querySelectorAll('#details .path').length})`);check('Node detail: '+id+'/'+node,state.selected===node && state.title===state.expected && state.paths>0);nodeClicks++;}
      results.labelOverflow.push(...await evaluate(`Array.from(document.querySelectorAll('.node text')).filter(t=>{const r=t.getBBox();return r.x+r.width>W-8||r.x<0}).map(t=>({view:current.id,text:t.textContent,width:t.getBBox().width}))`));
      const intersections=await evaluate(`(()=>{const hits=[];current.edges.forEach((e,i)=>{const parts=route(positions[e.a],positions[e.b],i).d.match(/[MLVH]|-?[0-9.]+/g);let x=0,y=0,k=0;while(k<parts.length){const cmd=parts[k++];let nx=x,ny=y;if(cmd==='M'||cmd==='L'){nx=Number(parts[k++]);ny=Number(parts[k++]);}else if(cmd==='V')ny=Number(parts[k++]);else if(cmd==='H')nx=Number(parts[k++]);if(cmd!=='M'){for(const [id,p]of Object.entries(positions)){if(id===e.a||id===e.b)continue;const insideX=Math.max(x,nx)>p.x+1&&Math.min(x,nx)<p.x+W-1;const insideY=Math.max(y,ny)>p.y+1&&Math.min(y,ny)<p.y+H-1;if((x===nx&&x>p.x+1&&x<p.x+W-1&&insideY)||(y===ny&&y>p.y+1&&y<p.y+H-1&&insideX))hits.push({edge:e.a+' → '+e.b,node:id});}}x=nx;y=ny;}});return hits;})()`);
      check('Edges avoid unrelated nodes: '+id,intersections.length===0,intersections);
      await click('.node[data-node="'+nodes[0]+'"]');
      const shot=await call('Page.captureScreenshot',{format:'png',captureBeyondViewport:false});
      await fs.mkdir(path.join(root,'renders'),{recursive:true});
      await fs.writeFile(path.join(root,'renders',id+'.png'),Buffer.from(shot.data,'base64'));
    }
    await click('.tab[data-id="overview"]');
    const before=await evaluate('scale');await click('#zoom-in');const after=await evaluate('scale');check('Zoom in',after>before,{before,after});
    await click('#zoom-out');check('Zoom out',await evaluate('scale')<after);
    const p=await evaluate(`(()=>{const r=document.querySelector('#graph').getBoundingClientRect();return{x:r.left+12,y:r.top+12,tx,ty}})()`);
    await call('Input.dispatchMouseEvent',{type:'mousePressed',x:p.x,y:p.y,button:'left',clickCount:1});
    await call('Input.dispatchMouseEvent',{type:'mouseMoved',x:p.x+68,y:p.y+44,button:'left',buttons:1});
    await call('Input.dispatchMouseEvent',{type:'mouseReleased',x:p.x+68,y:p.y+44,button:'left',clickCount:1});
    check('Drag pan',await evaluate(`Math.abs(tx-${p.tx}-68)<2&&Math.abs(ty-${p.ty}-44)<2`));
    await click('#fit');const scaleBeforeWheel=await evaluate('scale');
    await call('Input.dispatchMouseEvent',{type:'mouseWheel',x:600,y:400,deltaX:0,deltaY:-150});await frame();
    check('Wheel zoom',await evaluate('scale')>scaleBeforeWheel);await click('#fit');
    await evaluate(`document.querySelector('#search').value='announcement_admission';document.querySelector('#search').dispatchEvent(new Event('input'));`);
    check('Path search',await evaluate('document.querySelectorAll(".result").length>0'));
    await click('.result');check('Search navigation',await evaluate('selected==="admission" && current.id==="announcements"'));
    await click('.tab[data-id="inventory"]');check('Coverage index',await evaluate('document.querySelectorAll("#inventory tbody tr").length===DATA.inventory.length'));
    await click('#inventory details summary');check('File disclosure',await evaluate('document.querySelector("#inventory details").open'));
    await click('.tab[data-id="overview"]');
    await evaluate(`document.querySelector('.node[data-node="fetch"]').focus()`);
    await call('Input.dispatchKeyEvent',{type:'keyDown',key:'Enter',code:'Enter',windowsVirtualKeyCode:13});
    await call('Input.dispatchKeyEvent',{type:'keyUp',key:'Enter',code:'Enter',windowsVirtualKeyCode:13});
    check('Keyboard node detail',await evaluate('selected==="fetch"'));
    await click('.node[data-node="sources"]');await click('#fit');
    const overview=await call('Page.captureScreenshot',{format:'png',captureBeyondViewport:false});
    await fs.writeFile(path.join(root,'current-state.png'),Buffer.from(overview.data,'base64'));
    await call('Emulation.setDeviceMetricsOverride',{width:1280,height:800,deviceScaleFactor:1,mobile:false});await frame();
    check('Desktop layout 1280px',await evaluate('document.documentElement.scrollWidth<=innerWidth'));
    await call('Emulation.setDeviceMetricsOverride',{width:390,height:844,deviceScaleFactor:1,mobile:false});await frame();
    check('Mobile layout 390px',await evaluate('document.documentElement.scrollWidth<=innerWidth'));
    const mobile=await call('Page.captureScreenshot',{format:'png',captureBeyondViewport:false});await fs.writeFile(path.join(root,'renders','mobile.png'),Buffer.from(mobile.data,'base64'));
    check('No page external requests',results.requests.every(url=>url.startsWith('file:')||url.startsWith('data:')),results.requests);
    check('No console errors',results.consoleErrors.length===0,results.consoleErrors);
    check('No JavaScript exceptions',results.exceptions.length===0,results.exceptions);
    check('Node labels contained',results.labelOverflow.length===0,results.labelOverflow);
    results.nodeClicks=nodeClicks;results.passed=true;
  }catch(error){results.passed=false;results.failure=error.stack;process.exitCode=1;}
  finally{
    if(socket?.readyState===1){try{await call('Browser.close');}catch{}socket.close();}
    if(browser){for(let i=0;i<30&&browser.exitCode===null;i++)await sleep(100);if(browser.exitCode===null)browser.kill();}
    results.finishedAt=new Date().toISOString();results.temporaryProfile=profile;
    await fs.writeFile(path.join(root,'render-check.json'),JSON.stringify(results,null,2)+'\n');
    console.log(JSON.stringify({passed:results.passed,browser:results.browser,checks:results.checks.length,nodeClicks:results.nodeClicks,errors:results.consoleErrors.length,exceptions:results.exceptions.length,labelOverflow:results.labelOverflow,failure:results.failure,profile}));
  }
})();
