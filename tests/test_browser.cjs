// Real loopback Flask pages. All Redfish requests terminate in fake_devices.py.
const {chromium} = require('playwright');
const {spawn} = require('node:child_process');
const readline = require('node:readline');
const {once} = require('node:events');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');

async function main(){
  const login=require('node:crypto').randomBytes(24).toString('hex');
  const evidence=path.resolve(process.argv[2] || 'evidence');
  fs.mkdirSync(evidence,{recursive:false});
  const server=spawn(process.env.TEST_PYTHON || 'python3',['-B','fake_devices.py'],{
    cwd:__dirname,stdio:['ignore','pipe','pipe'],env:{...process.env,FIXTURE_LOGIN:login}});
  let browser;
  try{
    let errors='';
    server.stderr.on('data',buf=>{errors+=buf.toString();});
    const lines=readline.createInterface({input:server.stdout});
    const [port]=await Promise.race([once(lines,'line'),once(server,'exit').then(()=>{throw Error('Fixture startup failed')})]);
    const origin='http://127.0.0.1:'+Number(port);
    browser=await chromium.launch({
      executablePath:process.env.CHROME_PATH || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
      headless:true,args:['--disable-background-networking','--disable-sync','--no-first-run','--disable-component-update',
        '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost']});
    const context=await browser.newContext({httpCredentials:{username:'operator',password:login},
      viewport:{width:1920,height:1080},serviceWorkers:'block',locale:'zh-CN'});
    const page=await context.newPage();
    const errorsJs=[],external=[],posts=[];
    page.setDefaultTimeout(8000);
    page.on('pageerror',e=>errorsJs.push(e.message));
    let showcase=false, offline=false, injectedError=false;
    await page.route('**/*',async route=>{
      const req=route.request(), url=new URL(req.url());
      if(url.origin!==origin){external.push(url.origin);return route.abort();}
      if(req.method()==='POST') posts.push(url.pathname);
      if(url.pathname==='/api/state' && offline) return route.abort();
      if(url.pathname.startsWith('/api/tsr/') && injectedError)
        return route.fulfill({status:429,json:{ok:false}});
      // Mixed table states are display fixtures, not real tasks.
      if(url.pathname==='/api/state' && showcase){
        const response=await route.fetch({headers:{authorization:'Basic '+Buffer.from('operator:'+login).toString('base64')}});
        const data=await response.json();
        for(const row of data.servers) {
          const n=Number(row.ip.split('.').pop());
          row.model='PowerEdge '+['R750','R650','R760','R740xd'][n%4];
          if(n>=10){row.password_state='verified';row.password_ticket=null;}
          if(n===10) Object.assign(row,{operation:'update',running:true,status:'running'});
          if(n===11) Object.assign(row,{operation:'tsr',running:true,queued:true,status:'queued',firmware_state:'done'});
          if(n===12) Object.assign(row,{status:'success',last_result:{failed:['synthetic'],completed:['component']},firmware_state:'done'});
          if(n===13) Object.assign(row,{status:'success',last_result:{failed:['synthetic'],jobs_created:[]},firmware_state:'done'});
          if(n===14) Object.assign(row,{firmware_state:'done',tsr_state:'done'});
          if(n===15) Object.assign(row,{password_state:'unverified'});
        }
        data.queues.tsr=1;
        return route.fulfill({response,json:data});
      }
      await route.continue();
    });
    const rows=page.locator('#rows tr');
    const row=n=>page.locator('#rows tr[data-ip="192.0.2.'+n+'"]');
    const control=(n,kind)=>row(n).locator('[data-kind="'+kind+'"]');
    const count=async()=>page.evaluate(async()=>await(await fetch('/__synthetic/counts')).json());
    const screenshot=async name=>page.screenshot({path:path.join(evidence,name+'.png'),animations:'disabled'});
    const stable=async()=>page.locator('#connection.ok').waitFor();
    await page.goto(origin);
    await stable();
    await page.fill('#octets','8,9-16');
    await page.click('#load');
    await page.waitForFunction(()=>document.querySelectorAll('#rows [data-kind=password]:enabled').length===9);
    assert.deepEqual((await count()).writes,[]);
    assert(await control(8,'update').isDisabled());
    await control(8,'password').click();
    assert((await page.locator('#identity').innerText()).includes('LAB0008'));
    await page.keyboard.press('Escape');
    assert.deepEqual((await count()).writes,[]);
    await control(9,'password').click();
    await page.click('#proceed');
    await page.waitForFunction(()=>!document.querySelector('tr[data-ip="192.0.2.9"] [data-kind=update]').disabled);
    assert.deepEqual((await count()).writes,['192.0.2.9']);
    assert(await control(9,'password').isDisabled());
    await control(9,'update').click();
    assert((await page.locator('#warning').innerText()).includes('BIOS'));
    await page.click('#cancel');
    await control(9,'tsr').click();
    await page.click('#proceed');
    await page.waitForFunction(()=>document.querySelector('tr[data-ip="192.0.2.9"]').innerText.includes('已完成'));
    await page.click('nav [data-page=history]');
    await page.locator('#tasks tr').first().waitFor();
    assert((await page.locator('#tasks').innerText()).includes('LAB0009'));
    await page.click('nav [data-page=logs]');
    assert((await page.locator('#lines').innerText()).includes('192.0.2.9'));
    assert(!/SYNTHETIC_VALUE|RESPONSE_SECRET/.test(await page.locator('body').innerText()));
    await page.click('#clear');
    await page.click('#cancel');
    await page.click('nav [data-page=devices]');
    injectedError=true;
    await control(8,'tsr').click();
    await page.click('#proceed');
    await page.locator('#notice.fail').waitFor();
    assert((await page.locator('#notice').innerText()).includes('已满'));
    await page.locator('#notice button').click();
    injectedError=false;
    const readCount=posts.length;
    offline=true;
    await page.click('#refresh');
    await page.locator('#offline').waitFor();
    assert.equal(await rows.count(),9);
    assert.equal(await page.locator('#rows button:enabled').count(),0);
    assert(await page.locator('#load').isDisabled());
    offline=false;
    await stable();
    await page.reload();
    await stable();
    assert.equal(posts.length,readCount);
    assert.deepEqual((await count()).writes,['192.0.2.9']);
    showcase=true;
    await page.click('#refresh');
    await page.locator('text=部分完成，需核对').first().waitFor();
    assert((await row(13).innerText()).includes('失败'));
    await page.fill('#query','LAB0013');
    assert.equal(await rows.count(),1);
    await page.fill('#query','');
    await page.click('#stats [data-filter=running]');
    assert.equal(await rows.count(),1);
    await page.click('#stats [data-filter=all]');
    await page.locator('#query').blur();
    await screenshot('light-1920');
    await page.click('#theme');
    await page.reload();
    await stable();
    assert.equal(await page.locator('html').getAttribute('data-theme'),'dark');
    await screenshot('dark-1920');
    await control(8,'password').click();
    await screenshot('confirm-target');
    await page.click('#cancel');
    await page.setViewportSize({width:390,height:844});
    await page.waitForTimeout(300);
    await screenshot('narrow-390');
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth &&
      document.querySelector('.scroll').scrollWidth>document.querySelector('.scroll').clientWidth));
    await page.click('#menu');
    await page.click('nav [data-page=history]');
    await page.locator('#tasks tr').first().waitFor();
    await page.setViewportSize({width:1920,height:1080});
    await page.waitForTimeout(250);
    await screenshot('history');
    assert.deepEqual(external,[]);
    assert.deepEqual(errorsJs,[]);
    assert.equal(posts.filter(p=>p.startsWith('/api/password/')).length,1);
    assert.equal(posts.filter(p=>p.startsWith('/api/update/')).length,0);
    assert(!/SYNTHETIC_VALUE|RESPONSE_SECRET/.test(errors));
    console.log(JSON.stringify({chrome:browser.version(),posts,redfishWrites:(await count()).writes,external,errorsJs,viewports:['1920x1080','390x844']}));
  }finally{
    if(browser) await browser.close();
    server.kill('SIGTERM');
  }
}
main().catch(e=>{console.error(e.message,e.stack);process.exitCode=1;});
