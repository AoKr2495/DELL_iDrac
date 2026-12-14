'use strict';
const $ = id => document.getElementById(id);
const pages = ['devices','history','logs'];
const narrow = matchMedia('(max-width:899px)');
const pending = new Set();
let devices = [], messages = [], online = false, current = 'devices', filter = 'all';
let action, trigger, noticeTimer, rowSignature, reading, epoch = 0;
const operations = {
  password:['修改 iDRAC 密码','仅修改这台设备的已配置账号，并通过新连接核实登录与 SN。不会修改 BIOS、升级固件或重启。'],
  update:['固件升级','请先按现场 SOP 手动核对 BIOS 设置。此操作可能上传固件、创建任务并按原策略重启设备。'],
  tsr:['抓取 TSR','将为这台设备启动 SupportAssist 收集，并保存到原有 TSR 目录。同一 SN 的报告可能被替换。'],
  clear:['清空页面日志','此操作影响所有查看当前服务内存日志的人员。磁盘日志和任务历史会保留。']
};
const password = {unknown:['待识别','neutral'],required:['待修改','warn'],changing:['核验中','info'],
  verified:['已验证','good'],failed:['修改失败','fail'],blocked:['未修改','warn'],unverified:['待核对','warn']};
const phases = {idle:['未开始','neutral'],failed:['失败','fail'],done:['已完成','good'],
  partial:['部分完成，需核对','warn'],no_jobs:['未创建任务','warn'],review:['待核对','warn'],
  queued:['排队中','warn'],running:['运行中','info'],waiting:['等待执行','warn']};

function element(tag, text, cls) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}
function notice(text, tone='info') {
  clearTimeout(noticeTimer);
  $('notice').firstElementChild.textContent = text;
  $('notice').className = tone;
  $('notice').hidden = false;
  if (['info','good'].includes(tone)) noticeTimer = setTimeout(() => $('notice').hidden=true, 3000);
}
$('notice').lastElementChild.onclick = () => $('notice').hidden=true;
function theme(dark) {
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
  $('theme').querySelector('use').setAttribute('href',dark ? '#i-sun' : '#i-moon');
  $('theme').querySelector('span').textContent = dark ? '浅色模式' : '深色模式';
  $('theme').title = $('theme').querySelector('span').textContent;
  try { localStorage.setItem('tools.theme',document.documentElement.dataset.theme); } catch (_) {}
}
theme(document.documentElement.dataset.theme==='dark');
$('theme').onclick = () => theme(document.documentElement.dataset.theme!=='dark');
function side(open) {
  $('shell').classList.toggle('open',open && narrow.matches);
  $('shade').hidden = !open || !narrow.matches;
  $('menu').setAttribute('aria-expanded',narrow.matches ? String(open) : String(!$('shell').classList.contains('compact')));
  if (narrow.matches && open) document.querySelector('nav button[aria-current]').focus();
}
$('menu').onclick = () => {
  if (!narrow.matches) $('shell').classList.toggle('compact');
  side(!$('shell').classList.contains('open'));
};
$('shade').onclick = () => {side(false); $('menu').focus();};
document.addEventListener('keydown',event => {
  if (event.key==='Escape' && !$('shade').hidden) $('shade').click();
});
narrow.addEventListener('change', () => side(false));
side(false);
document.querySelectorAll('nav button').forEach(btn => btn.onclick=() => {
  current = btn.dataset.page;
  pages.forEach(p => $(p).hidden=p!==current);
  document.querySelectorAll('nav button').forEach(b => b.removeAttribute('aria-current'));
  btn.setAttribute('aria-current','page');
  $('breadcrumb').textContent=btn.title;
  side(false);
  if (current==='history') historyRead();
  if (current==='logs') logs();
});
async function request(path, options={}) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), options.method ? 110000 : 7000);
  try {
    const res=await fetch(path,{cache:'no-store',redirect:'error',signal:controller.signal,...options});
    if (!res.ok) {
      const error=new Error();
      error.http=res.status;
      if (path.startsWith('/api/password/') && res.status===409) {
        const data=await res.json().catch(()=>({}));
        if (['failed','unverified','blocked'].includes(data.state)) error.reason=data.state;
      }
      throw error;
    }
    return await res.json();
  } finally { clearTimeout(timeout); }
}
function explanation(err) {
  if (err.reason==='unverified') return '状态待核对，请检查设备后重新加载，不要直接重试。';
  if (err.reason==='blocked') return '账号未核实，未执行改密。';
  if (err.reason==='failed') return '设备拒绝改密，请核对配置。';
  return ({400:'请求无效，请核对输入。',401:'授权已失效。',403:'此操作未获授权。',404:'设备不存在，请重新加载。',
    409:'设备忙或确认已过期，请核对设备状态。',429:'任务队列已满，请稍后再试。'})[err.http] ||
    '未获得可靠回执，请先核对状态，不要重复提交。';
}
function result(s, kind) {
  if (s.operation===kind && s.queued) return 'queued';
  if (s.operation===kind && s.running) return s.status==='waiting_for_active_slot' ? 'waiting' : 'running';
  if (kind==='update' && s.last_result?.failed?.length) return s.last_result.completed?.length ? 'partial' : 'failed';
  return (kind==='update' ? s.firmware_state : s.tsr_state) || 'idle';
}
function classify(s) {
  const update=result(s,'update'), tsr=result(s,'tsr');
  const failed=[update,tsr,s.password_state].some(v=>['failed','partial','unverified','blocked','review','no_jobs'].includes(v))
    || /fail/i.test(s.status);
  const queued=!!s.queued || s.status==='waiting_for_active_slot' || s.status==='Queued for loading';
  const running=!!s.running && !queued;
  const label=queued ? phases.queued : running ? [s.operation==='load'?'识别中':'运行中','info'] :
    failed ? ['需核对','fail'] : s.loaded ? ['已加载','good'] : ['待识别','neutral'];
  return {all:true,online:!!s.loaded && online,queued,running,failed,label,update,tsr};
}
function allowed(s,kind) {
  if (!online || !s.loaded || s.running || s.queued || s.operation || pending.has(s.ip)) return false;
  if (kind==='password') return !!s.password_ticket && s.password_state==='required';
  if (kind==='update') return s.password_state==='verified';
  return !!s.sn && !['N/A','Unknown'].includes(s.sn);
}
function badge(pair) {
  const [text,tone]=pair || phases.review;
  return element('span',text,'tag '+tone);
}
function render() {
  $('load').disabled=!online || pending.has('load');
  $('clear').disabled=!online || pending.has('clear');
  const term=$('query').value.trim().toLowerCase();
  const entries=devices.map(s=>[s,classify(s)]);
  document.querySelectorAll('#stats button').forEach(btn=>{
    btn.querySelector('strong').textContent=entries.filter(([,info])=>info[btn.dataset.filter]).length;
    btn.setAttribute('aria-pressed',String(btn.dataset.filter===filter));
  });
  const shown=entries.filter(([s,info])=>info[filter] && [s.ip,s.sn,s.model].some(v=>String(v).toLowerCase().includes(term)));
  $('total').textContent=shown.length;
  $('empty').hidden=!!shown.length;
  $('empty').querySelector('h3').textContent=devices.length ? '没有匹配的设备' : '还没有加载设备';
  $('empty').querySelector('p').textContent=devices.length ? '请更换筛选条件或搜索词。' : '在上方输入 IP 末段后点击「加载设备」。';
  const signature=JSON.stringify([shown,online,Array.from(pending)]);
  if (signature===rowSignature) return;
  rowSignature=signature;
  const fragment=document.createDocumentFragment();
  for (const [s,info] of shown) {
    const row=element('tr',undefined,info.label[1]);
    row.dataset.ip=s.ip;
    for (const val of [s.ip,s.sn,s.model]) row.append(element('td',val||'—'));
    for (const pair of [online ? info.label : ['离线快照','warn'],password[s.password_state],phases[info.update],phases[info.tsr]]) {
      const cell=element('td'); cell.append(badge(pair)); row.append(cell);
    }
    const controls=element('div',undefined,'row-actions');
    for (const kind of ['password','update','tsr']) {
      const button=element('button',operations[kind][0]);
      button.dataset.kind=kind;
      button.disabled=!allowed(s,kind);
      button.setAttribute('aria-label',operations[kind][0]+' '+s.ip+' '+s.sn);
      button.title=kind==='update' && s.password_state!=='verified' ? '请先修改并验证 iDRAC 密码' :
        operations[kind][0]+' · '+s.ip+' · '+s.sn;
      button.onclick=()=>ask(kind,s,button);
      controls.append(button);
    }
    const cell=element('td'); cell.append(controls); row.append(cell); fragment.append(row);
  }
  $('rows').replaceChildren(fragment);
}
function logs() {
  const term=$('logQuery').value.trim().toLowerCase();
  const lines=messages.filter(line=>String(line).toLowerCase().includes(term));
  const box=$('lines');
  const end=box.scrollHeight-box.scrollTop-box.clientHeight<30;
  box.textContent=lines.join('\n') || '暂无匹配的日志';
  if (end) box.scrollTop=box.scrollHeight;
}
$('logQuery').oninput=logs;
$('query').oninput=render;
document.querySelectorAll('#stats button').forEach(btn=>btn.onclick=()=>{filter=btn.dataset.filter;render();});
function connection(ok) {
  online=ok;
  $('connection').textContent=ok?'服务已连接':'已断开';
  $('connection').className='connection '+(ok?'ok':'off');
  $('offline').hidden=ok;
  if (!ok && $('confirm').open) $('confirm').close();
}
async function refresh() {
  if (reading) return;
  reading=true;
  const before=epoch;
  try {
    const data=await request('/api/state');
    if (before!==epoch) return;
    if (!Array.isArray(data.servers) || !Array.isArray(data.logs)) throw new Error();
    devices=data.servers.sort((a,b)=>a.ip.localeCompare(b.ip,'en',{numeric:true})); messages=data.logs;
    connection(true);
    $('last').textContent='更新于 '+new Date().toLocaleTimeString('zh-CN',{hour12:false});
    $('queues').textContent='固件队列 '+data.queues.update+'　TSR 队列 '+data.queues.tsr;
    if(current==='logs') logs();
  } catch (_) { if (before===epoch) connection(false); }
  finally { reading=false; render(); }
}
async function historyRead() {
  try {
    const data=await request('/api/history');
    const fragment=document.createDocumentFragment();
    for (const task of data.tasks.slice(0,100)) {
      const row=element('tr');
      const trace=task.latest_status==='success' ? '记录完成，待核实' :
        ({queued:'排队中',running:'运行中',waiting_for_active_slot:'等待执行',failed:'失败'})[task.latest_status] || '待核对';
      for(const val of [new Date(task.time).toLocaleString('zh-CN',{hour12:false}),task.ip,task.sn,
        task.task_type==='update'?'固件升级':'抓取 TSR',trace,[task.message,task.tsr_path].filter(Boolean).join(' · ')]) {
        row.append(element('td',val||'—'));
      }
      fragment.append(row);
    }
    $('tasks').replaceChildren(fragment);
    $('historyEmpty').hidden=!!data.tasks.length;
  } catch (_) { notice('历史记录读取失败，现有记录可能已过期。','fail'); }
}
$('refresh').onclick=()=>{refresh();if(current==='history')historyRead();};
$('readHistory').onclick=historyRead;
function ask(kind,s,button) {
  if (!online || (s && !allowed(s,kind)) || $('confirm').open) return;
  trigger=button; action={kind,s};
  $('confirmTitle').textContent=operations[kind][0];
  $('warning').textContent=operations[kind][1];
  $('identity').replaceChildren();
  for (const [label,value] of (s ? [['目标 IP',s.ip],['序列号 SN',s.sn],['型号',s.model]] : [['目标','当前 Tools 服务']])) {
    $('identity').append(element('dt',label),element('dd',value));
  }
  $('proceed').textContent='确认'+operations[kind][0];
  $('proceed').className=['password','update','clear'].includes(kind)?'primary danger':'primary';
  $('confirm').showModal();
}
$('clear').onclick=()=>ask('clear',null,$('clear'));
$('cancel').onclick=()=>$('confirm').close();
$('confirm').onclose=()=>{if(trigger?.isConnected)trigger.focus();action=null;};
async function submit(key,path,options,title) {
  if (!online || pending.has(key)) return;
  pending.add(key); epoch++; render();
  try {
    const result=await request(path,{...options,method:'POST'});
    if (!result.ok) throw new Error();
    if (path.startsWith('/api/password/')) {
      if (result.state!=='verified') throw new Error();
      notice(title+' 登录及 SN 已验证。请按现场 SOP 手动修改 BIOS。','good');
    } else if (key==='load') {
      filter='all'; $('query').value=''; notice('加载请求已受理，正在识别设备。');
    } else if (key==='clear') notice('已清空页面日志。','good');
    else notice(title+' 已排队，尚未完成。');
  } catch (err) {
    if (!err.http) connection(false);
    notice(title+' '+explanation(err),'fail');
  } finally {
    pending.delete(key); epoch++; await refresh(); render();
  }
}
$('proceed').onclick=()=>{
  if (!action) return;
  const {kind,s}=action;
  $('confirm').close();
  if (!s) return submit('clear','/api/logs/clear',{},'清空日志');
  const fresh=devices.find(row=>row.ip===s.ip);
  if (!fresh || !allowed(fresh,kind) || fresh.sn!==s.sn || fresh.row_id!==s.row_id ||
      fresh.password_ticket!==s.password_ticket) return notice('设备信息已变化，请重新核对目标。','warn');
  const opts={headers:{'X-Device-Row':s.row_id}};
  if(kind==='password'){
    opts.headers['Content-Type']='application/json';
    opts.headers['X-iDRAC-Action']='change-password';
    opts.body=JSON.stringify({sn:s.sn,ticket:s.password_ticket});
  }
  submit(s.ip,'/api/'+kind+'/'+encodeURIComponent(s.ip),opts,s.ip+' · '+s.sn);
};
$('loadForm').onsubmit=e=>{
  e.preventDefault();
  const octets=$('octets').value.replace(/\s/g,'');
  const valid=octets.split(',').every(part=>{
    if(!/^\d{1,3}(-\d{1,3})?$/.test(part))return false;
    const [a,b=a]=part.split('-').map(Number);
    return a>=1 && a<=b && b<=254;
  });
  if(!valid) return notice('请输入 1 到 254 之间的 IP 末段或范围。','warn');
  submit('load','/api/load',{headers:{'Content-Type':'application/json'},body:JSON.stringify({octets})},'加载设备');
};
refresh();
setInterval(refresh,2000);
setInterval(()=>{if (current==='history' && online) historyRead();},30000);
