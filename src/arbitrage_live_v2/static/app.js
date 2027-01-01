'use strict';
const $ = s => document.querySelector(s);
const el = (tag, text, cls) => {const e=document.createElement(tag); if(text!==undefined)e.textContent=text; if(cls)e.className=cls; return e;};
let state, csrf, refreshBusy=false, eventsLoaded=false, configDirty=false, networkDirty=false;
let diagnosticsExpiresAt=0, credentialPosting=false;
let eventBefore=null,eventLoading=false,eventRequestId=0,eventPaged=false;
let lastStateReceivedAt=0, stateStale=true;
const names={overview:'运行概览',strategy:'策略管理',orders:'订单与持仓',settings:'设置与风控',history:'历史排查'};
const money=v=>v===null||v===undefined?'—':Number(v).toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:4});
const time=us=>us?new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false}).format(us/1000):'—';
const short=v=>v?`${v.slice(0,10)}…${v.slice(-6)}`:'—';
const statusNames={INTENT:'本地意图',PREPARED:'已签名未发送',SUBMITTING:'提交中',ACKNOWLEDGED:'已接受，待核对',PARTIAL:'部分确认，余量未决',UNKNOWN:'结果未知，冻结中',CANCEL_REQUESTED:'撤单核对中',FILLED:'全部确认',PARTIAL_FILLED:'部分成交，余量结束',CANCELED:'未成交已结束',REJECTED:'已拒绝',OPEN:'持仓待结算',RESOLVED:'官方已结算'};
const openStates=new Set(['INTENT','PREPARED','SUBMITTING','ACKNOWLEDGED','PARTIAL','UNKNOWN','CANCEL_REQUESTED']);
function notify(message,error=false){const box=$('#feedback');box.textContent=message;box.className=`notice${error?' danger':''}`;box.hidden=false;}
async function api(path,body,timeout=8000){const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),timeout);try{const r=await fetch(path,{method:body===undefined?'GET':'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':csrf||''},body:body===undefined?undefined:JSON.stringify(body),signal:controller.signal});const value=await r.json();if(!r.ok)throw Error(value.error||'请求失败');return value;}catch(e){if(e.name==='AbortError')throw Error(`本机接口超过${timeout/1000}秒未响应，请检查程序运行状态。`);throw e;}finally{clearTimeout(timer);}}
async function action(path,body,message){try{await api(path,body);notify(message);await refresh();await loadEvents();return true;}catch(e){notify(e.message,true);return false;}}
function kv(parent,label,value,cls){const row=el('div',undefined,'kv');row.append(el('span',label),el('span',value,cls));parent.append(row);}
function empty(parent,text){parent.replaceChildren(el('div',text,'empty'));}
function button(text,run,cls='quiet'){const b=el('button',text,`button ${cls}`);b.type='button';b.addEventListener('click',run);return b;}
function table(parent,headers,rows,emptyText){if(!rows.length){empty(parent,emptyText);return;}const t=el('table'),h=el('tr');headers.forEach(v=>h.append(el('th',v)));const head=el('thead');head.append(h);const body=el('tbody');rows.forEach(cells=>{const tr=el('tr');cells.forEach(value=>{const td=el('td');if(value instanceof Node)td.append(value);else td.textContent=value??'—';tr.append(td);});body.append(tr);});t.append(head,body);parent.replaceChildren(t);}
function idCell(value,detail){const p=el('div'),c=el('code',short(value));c.title=value||'';p.append(c);if(detail)p.append(el('small',detail));return p;}
function route(){const page=location.hash.slice(1)||'overview';document.querySelectorAll('[data-page]').forEach(x=>x.hidden=x.dataset.page!==(names[page]?page:'overview'));document.querySelectorAll('[data-nav]').forEach(x=>{x.classList.toggle('active',x.dataset.nav===page);if(x.dataset.nav===page)x.setAttribute('aria-current','page');else x.removeAttribute('aria-current');});$('#page-name').textContent=names[page]||names.overview;}
addEventListener('hashchange',route);route();
const labels={id:'策略ID',name:'策略名称',mode:'模式',minRemaining:'入场最少剩余秒',maxRemaining:'入场最多剩余秒',askMin:'卖一下限',askMax:'卖一上限',strictCap:'严格净价上限',lagMs:'已收盘发布延迟 / ms',timeframe:'指标周期 / 分钟',period:'ATR周期',factor:'Supertrend系数',emaMinutes:'EMA过滤周期',gapReset:'断档重置',threshold:'连续局数',horizon:'跟随窗口 / 场',reverse:'反向信号',signal:'信号编号',group:'规则组',params:'量价条件',action:'跟随方向'};
function renderBundles(){const list=$('#bundle-list');list.replaceChildren();if(!state.bundles.length){empty(list,'尚无策略包，请先选择文件。');return;}state.bundles.forEach(bundle=>{const card=el('article',undefined,'panel'),head=el('div',undefined,'bundle-heading'),info=el('div');info.append(el('p',`${bundle.strategy.id} · ${bundle.sizing.mode==='martin11'?'11档倍投':'固定金额'}`,'eyebrow'),el('h2',bundle.strategy.name),el('p',`定义版本 ${bundle.strategy.definitionVersion} · 来源 ${bundle.provenance.source}`,'muted'));const controls=el('div',undefined,'config-actions');controls.append(button('继续原实例 / 首次激活',()=>action('/api/activate',{contentHash:bundle.contentHash},'已进入观察模式；已有实例的档位与轮次保留。')),button('明确另建首档实例',()=>{if(confirm('另建实例将从首档开始。旧亏损、失败、未决与持仓仍纳入全局风控。仅创建观察实例，确认继续？'))action('/api/activate',{contentHash:bundle.contentHash,newInstance:true},'已另建观察实例；全局损失与冻结保留。');}));head.append(info,controls);card.append(head);
  if(bundle.protected){kv(card,'定义指纹',bundle.definitionHash);kv(card,'策略内容','已验证签名及兼容性 · 规则保密');list.append(card);return;}
  if(bundle.runtime.family==='t121'){
    const d=bundle.strategy.definition;
    card.append(el('p',`T121 · ${d.action}向 · ${d.horizon?d.horizon+' 场':'不限场数'}。按上根已收盘五分钟线判断；方向锁定后，每场最多发送一次。窗口到期保留档位，赢后回首档。`,'muted'));
  }
  const rules=el('div',undefined,'rules');Object.entries(bundle.strategy.definition).forEach(([k,v])=>kv(rules,labels[k]||k,k==='params'?v.join(' / '):k==='horizon'&&v===0?'不限场数':v===null?'无':typeof v==='boolean'?(v?'是':'否'):String(v)));card.append(rules);const details=el('details'),summary=el('summary','版本、哈希与完整原始包');details.append(summary);kv(details,'运行核心',`${bundle.runtime.family} / ${bundle.runtime.version}`);kv(details,'运行核心源码哈希',bundle.runtime.sourceHash);kv(details,'定义哈希',bundle.definitionHash);kv(details,'内容哈希',bundle.contentHash);kv(details,'原注册表指纹',bundle.provenance.registryFingerprint);kv(details,'行情依赖',bundle.requiredData.feeds.join(' / '));kv(details,'纸上执行参考',JSON.stringify(bundle.executionReference));const raw=el('pre',JSON.stringify(bundle,null,2));details.append(raw);card.append(details);list.append(card);});}
function renderStrategy(active){
  const p=$('#active-summary'),extra=$('#strategy-detail');p.replaceChildren();extra.replaceChildren();
  $('#strategy-more').hidden=!active;$('#entry-details').hidden=Boolean(state.license||!active);
  if(!active){empty(p,'还没有运行中的策略。选择策略包后，先观察信号。');return;}
  const b=currentBundle(),a=active.account,c=state.capital,plan=c.plan;
  p.append(el('strong',b.strategy.name),el('span',b.sizing.mode==='martin11'?'11 档倍投':'固定金额','tag'));
  kv(p,'当前档位',plan.failureStopped?'第 11 档失败，已停止':'第 '+plan.currentLevel+' / '+plan.maxLevels+' 档');
  kv(p,'下一笔含费上限',plan.failureStopped?'已停止':plan.amountsReady?money(plan.nextBudget)+' U':'费用待核验 · 本金 '+money(plan.nextAmount)+' U');
  kv(p,'本轮已实现损益',money(a.cyclePnl)+' U',Number(a.cyclePnl)<0?'negative':'');
  kv(extra,'策略 ID',b.strategy.id);
  if(!b.protected&&b.runtime.family==='t121')kv(extra,'T121 跟随规则',b.strategy.definition.action+'向 · 每场最多发送一次');
  kv(extra,'金额口径',plan.amountMode==='principal'?'本金固定，手续费另计':'含费总预算');
  if(plan.amountMode==='principal')kv(extra,'本金 / 手续费预留',money(plan.nextPrincipal??plan.nextAmount)+' / '+(plan.amountsReady?money(plan.nextFeeReserve):'待核验')+' U');
  kv(extra,'剩余最坏需求（含下一单）',money(plan.remainingWorst)+' U');
  kv(p,c.capitalMode==='auto'?'自动分档 · 当前可用':'计入风控可覆盖',coverageText(c));
  if(c.coverageStop)p.append(el('p',stopText(c),'muted'));
  kv(extra,'仅按平台可用资金',coverageText(c,true));kv(extra,'实例 ID',short(active.id));kv(extra,'配置哈希 / 风控版本',short(active.configHash)+' / v'+plan.version);
  kv(extra,'已结算',a.wins+' 胜 / '+a.losses+' 负');
  if(a.stopped)p.append(el('p',a.stopReason||'实例停止，原轮次保留','negative'));
  if(active.unsentRecheck)kv(p,'本地未发送','等待原方向盘口恢复，最多再尝试一次');
  if(active.executionRetry)kv(p,'等待 FOK 重试','第 '+(active.executionRetry.attempt-1-(active.executionRetry.localRecheckUsed?1:0))+' 次 · '+time(active.executionRetry.expiresUs)+' 到期');
  kv(extra,state.liveEnabled?'实盘判断':'观察判断',active.reason||'等待策略判断');
}
const accountStages={identity:'身份',connect:'连接检查',balance:'余额与授权',orders:'外部挂单',commit:'结果校验'};
function elapsedText(us){
  const n=Math.floor((us||0)/1e6);
  return [n>=3600&&`${Math.floor(n/3600)} 小时`,n>=60&&`${Math.floor(n/60)%60} 分`,`${n%60} 秒`].filter(Boolean).join(' ');
}
function accountFacts(d){
  const facts=[];
  if(d.consecutiveFailures)facts.push(`连续失败 ${d.consecutiveFailures} 次`);
  if(d.outageUs!=null)facts.push(`恢复用时 ${elapsedText(d.outageUs)}`);
  if(d.resetCount)facts.push(`已释放旧连接 ${d.resetCount} 次`);
  for(const [key,label] of Object.entries(accountStages)){
    const us=d.timingsUs?.[key];
    if(us!=null)facts.push(`${label} ${+(us/1000).toFixed(1)} ms`);
  }
  return facts.join(' · ');
}
function walletValid(){return state.wallet.atUs>0&&state.atUs>=state.wallet.atUs&&state.atUs-state.wallet.atUs<=state.config.maxWalletAgeUs;}
function accountSummary(){
  const h=state.accountHealth;
  if(!h||h.status==='idle')return '等待首次只读核对';
  if(h.status==='checking')return `正在核对 · ${accountStages[h.current.stage]||'准备中'} · ${elapsedText(h.current.durationUs)}`;
  if(h.status==='failed')return h.lastError.message;
  if(h.status==='discarded')return '快照已丢弃，等待重新核对';
  return walletValid()?'已核对，快照有效':'上次已成功，当前等待新快照';
}
function renderAccountHealth(){
  const box=$('#account-health'),detail=$('#account-evidence'),h=state.accountHealth;
  box.replaceChildren();detail.replaceChildren();if(!h)return;
  kv(box,'账户只读核对',accountSummary(),walletValid()?'positive':'warning');
  kv(box,'上次成功',time(h.lastSuccessUs));
  if(h.consecutiveFailures){
    kv(box,'连续失败',`${h.consecutiveFailures} 次 · 连续网络故障 ${h.networkFailures} 次`,'warning');
    if(h.status!=='failed')kv(box,'上次失败',h.lastError.message,'warning');
    if(h.awaitingVerification)kv(box,'自动恢复','已释放旧连接，等待新连接核对通过');
  }
  if(h.latest.atUs)kv(detail,'最近一次完成',`${time(h.latest.atUs)} · 共 ${+(h.latest.durationUs/1000).toFixed(1)} ms`);
  if(h.latest.timingsUs)kv(detail,'分步耗时',accountFacts(h.latest));
  if(h.lastError.atUs)kv(detail,'最近一次失败',`${time(h.lastError.atUs)} · ${h.lastError.message}`);
  kv(detail,'释放旧查询连接',h.resetCount?`${h.resetCount} 次 · 最近 ${time(h.lastResetUs)}`:'本次会话未触发');
}
function recoveryStatus(hold){
  if(hold.stage!=='clock')return hold.reason;
  const link=state.feed.connectivity,clock=state.feed.timeSync;
  if(link?.code==='public_timeouts')return 'Binance 和 Polymarket 校时均超时，正在自动重连。请检查网络和代理节点。';
  if(hold.passed>0)return '首次校时通过，等待第二次确认。';
  return clockFailure(clock)||hold.reason;
}
function renderReadiness(){
  renderAccountHealth();
  const r=state.readiness,hero=$('#readiness-hero');hero.dataset.status=r.status;
  const hold=state.liveControl?.clockHold;
  const clockStop=!state.liveEnabled&&state.liveControl?.current?.code==='clock_reanchored';
  $('#reason').textContent=hold?'实盘暂时挂起，等待自动恢复':clockStop?'校时保护已停止实盘，需手动开启':r.title;
  $('#reason-detail').textContent=hold?`${recoveryStatus(hold)} 已挂起 ${elapsedText(hold.durationUs)}`:clockStop?state.liveControl.current.message:r.detail;
  $('#readiness-count').textContent=r.blockingCount?`${r.blockingCount} 项待处理`:r.entryBlockingCount?'等待入场条件':`${r.checks.length} 项通过`;
  $('#readiness-count').className=`badge ${r.blockingCount?'blocked':''}`;
  $('#readiness-explanation').textContent=r.blockingCount?'以下基础条件阻止开启或新增真实订单。':r.entryBlockingCount?(state.liveEnabled?'实盘已授权，等待入场条件。':'基础条件通过，可明确开启实盘。当前入场条件未通过，尚不能下单。'):'当前执行条件已通过。等待策略机会属于正常状态，不会立即下单。';
  const blockers=$('#readiness-blockers'),blockerDigest=JSON.stringify(r.blockers);
  if(blockers.dataset.digest!==blockerDigest){blockers.replaceChildren();for(const c of r.blockers){const row=el('div',undefined,'readiness-issue'),head=el('div',undefined,'readiness-issue-head'),a=el('a',c.action,'readiness-action');a.href=`#${c.target}`;a.dataset.settingsTarget=['risk','capital','allocation'].includes(c.id)?'risk':['clock','public','fee','network','market','book_UP','book_DOWN','spot','data'].includes(c.id)?'network':'account';head.append(el('strong',c.label),el('span','未通过','warning'));row.append(head,el('p',c.message),a);blockers.append(row);}blockers.dataset.digest=blockerDigest;}
  const waits=$('#readiness-waits');waits.replaceChildren();for(const message of r.waits)waits.append(el('p',message,'muted'));
  const passed=$('#readiness-passed'),good=r.checks.filter(c=>c.passed),passedDigest=JSON.stringify(good);if(passed.dataset.digest!==passedDigest){passed.replaceChildren();for(const c of good)passed.append(el('li',`${c.label}：${c.message}`));passed.dataset.digest=passedDigest;}$('#passed-checks-title').textContent=`查看已通过的 ${good.length} 项检查`;
  const feedKeys=new Set(['public','market','clock','book_UP','book_DOWN','fee','spot','data','settlement']),feedChecks=r.checks.filter(c=>feedKeys.has(c.id)),feedBlocked=feedChecks.filter(c=>!c.passed);
  $('#feed-overall').textContent=feedBlocked.length?`行情待处理 ${feedBlocked.length} 项`:state.health?.polymarket_book?.status==='standby'?'本场盘口省流中':'行情输入已就绪';$('#feed-overall').className=`badge ${feedBlocked.length?'blocked':''}`;
  $('#open-live').textContent=state.liveEnabled?(r.blockingCount?'实盘暂时挂起':'实盘已开启'):r.canEnable?'开启实盘…':'查看实盘检查…';
  $('#live-confirm').disabled=!r.canEnable;
  $('#check-count').textContent=$('#readiness-count').textContent;$('#feed-count').textContent=$('#feed-overall').textContent;
  const stop=state.liveControl?.current;
  $('#stop-count').textContent=!state.liveEnabled&&stop?.evidence==='recorded_transition'?stop.message:'';
  const next=$('#next-action');next.hidden=true;
  if(!state.liveEnabled&&!hold&&!clockStop){
    const inactive=state.license&&!state.license.active&&!state.license.finishing;
    if(inactive||!state.active){
      $('#reason').textContent=inactive?(state.license.expires?'授权已到期':'先激活这台设备'):'选择一个策略开始观察';
      $('#reason-detail').textContent=inactive?'激活后仍需手动开启实盘。旧订单与持仓继续核对。':'导入策略，核对账户与资金设置，再决定是否开启实盘。';
      next.hidden=false;next.href=inactive?'#overview':'#strategy';next.textContent=inactive?'办理激活或续期 →':'前往策略管理 →';
      next.onclick=inactive?()=>{$('#license-panel').open=true;$('#license-device').focus();}:null;
    }else if(stop?.evidence==='recorded_transition'&&stop.code!=='user_pause'){
      $('#reason').textContent='实盘已停止';$('#reason-detail').textContent=stop.message;
    }
  }
  renderEntryStatus();
  window.renderMotion?.(state);
  if($('#live-dialog').open)renderLiveReview();
}
function renderEntryStatus(){
  const view=state.entryStatus,summary=$('#entry-summary'),current=$('#entry-current'),updated=$('#entry-updated');
  if(state.license&&state.active){current.textContent=state.instances.find(i=>i.id===state.active)?.reason||'等待策略信号';updated.textContent='';return;}
  if(!view){current.textContent='当前版本尚无逐项判断详情';summary.textContent='等待入场条件详情';return;}
  const last=view.lastDecision,mode=view.mode==='live'?'实盘':'观察（非真实订单）',counts=view.counts;
  current.textContent=last?`${last.fresh?'最近实际判断':'上次判断（已过期或模式已变）'}：${last.reason}`:view.message||'等待执行循环产生实际判断';
  updated.textContent=`当前模式：${mode} · 快照 ${time(view.atUs)}${last?` · 实际判断 ${time(last.atUs)}`:' · 尚无本次运行的实际判断记录'}`;
  summary.textContent=counts?`展开入场条件：${counts.passed}项通过 · ${counts.unmet}项未满足 · ${counts.waiting}项等待 / 待判断`:'展开入场条件：等待策略激活或详情恢复';
  const body=$('#entry-groups'),digest=JSON.stringify(view.groups);
  if(body.dataset.digest!==digest){body.replaceChildren();const baseOpen=body.querySelector('[data-entry-baseline]')?.open||false;for(const g of [...view.groups].sort((a,b)=>['strategy','order','baseline'].indexOf(a.id)-['strategy','order','baseline'].indexOf(b.id))){const section=el(g.id==='baseline'?'details':'section',undefined,'entry-group');if(g.id==='baseline'){section.dataset.entryBaseline='true';section.open=baseOpen;}section.append(el(g.id==='baseline'?'summary':'h3',`${g.label} · ${g.counts.unmet}项未满足 / ${g.counts.waiting}项等待`));const list=el('ul',undefined,'entry-checks');for(const c of g.checks){const row=el('li',undefined,`entry-check ${c.status}`),head=el('div',undefined,'entry-check-head');head.append(el('strong',c.label),el('span',({passed:'通过',unmet:'未满足',waiting:'等待 / 待判断'})[c.status],'entry-state'));row.append(head,el('p',c.message));list.append(row);}section.append(list);body.append(section);}body.dataset.digest=digest;}
  const facts=$('#entry-facts');facts.replaceChildren();if(view.facts.length){facts.append(el('h3','共享核心当前输入与分数'));for(const f of view.facts)kv(facts,f.label,typeof f.value==='number'?Number(f.value.toFixed(6)).toString():String(f.value));}if(view.windowExpiresUs)kv(facts,'跟随窗口到期（北京时间）',time(view.windowExpiresUs));
  const candidates=$('#entry-candidates');candidates.replaceChildren();if(view.candidates.length){candidates.append(el('h3',view.side?`订单预检 · 当前方向 ${view.side}`:'订单预检 · 方向尚未产生'),el('p','两侧是备选，不计为两项必须同时满足的入场条件。','muted'));for(const p of view.candidates)candidates.append(el('p',`${p.side}：${p.allowed?'本地订单预检通过，平台仍可拒绝':'本地订单预检未通过'} · ${p.message}`,p.allowed?'muted':'warning'));}
}
function renderLiveReview(){
  const p=$('#live-review');p.replaceChildren();const active=state.instances.find(i=>i.id===state.active),policy=state.executionPolicy;
  kv(p,'当前策略',active?state.bundles.find(b=>b.contentHash===active.contentHash).strategy.name:'未激活');
  kv(p,'下一笔本金＋手续费总上限',active?`${money(state.capital.plan.nextBudget)} U`:'—');
  if(active){
    kv(p,modeLabel(state.capital),coverageText(state.capital));
    if(state.capital.capitalMode==='auto')p.append(el('p','自动分档可使用全部可用资金。余额或授权增加，风险额度可能随之扩大。','warning'));
  }
  kv(p,'最低份额校验',policy.minOrderPolicy==='venue'?'仅提示，允许尝试；平台/SDK仍可拒绝':'本地严格拦截');
  kv(p,'自动单深度复查',reviewLabel(policy));
  kv(p,'额外盘口余量',policy.depthHeadroomEnabled?`开启，占用上限${policy.maxDepthUsagePct}%`:'关闭');
  kv(p,'未发送时复判',policy.localBookRecheck?'开启，确认未发送时本场可再尝试一次':'关闭');
  kv(p,'明确零成交后重试',policy.firstSubmissionOnly?'T121 每场最多发送一次，零成交不重试':policy.fokRetryEnabled?`最多${policy.fokMaxRetries}次（不含首次），间隔${policy.fokRetryIntervalMs}ms，有效期${policy.fokRetryWindowMs}ms；与原纸上执行不同`:'关闭，本场同方向只试一次');
  kv(p,'最新检查',time(state.readiness.atUs));
  if(state.gates.length){const list=el('ul');state.gates.forEach(v=>list.append(el('li',v)));p.append(list);}
  p.append(el('p',state.readiness.canEnable?'基础条件通过，可明确开启。仍需等待原策略信号及实际方向的入场条件；签名前和发送前会再次核对。':'基础条件尚未通过，暂不能开启。','muted'));
}
function markStateStale(){
  depthRequest++;$('#test-depth').replaceChildren();$('#test-depth-time').textContent='等待本机状态更新';
  stateStale=true;renderCredentialSetup();$('#connection-error').hidden=false;$('#readiness-hero').dataset.status='stale';
  $('#reason').textContent='状态已过期，无法确认实盘条件';$('#reason-detail').textContent='请恢复本机控制台连接；此页面不能确认后台是否仍在运行或交易。';
  $('#readiness-count').textContent='状态过期';$('#readiness-count').className='badge blocked';
  $('#readiness-explanation').textContent='以下是已过期的上次快照，不能用于确认当前是否可以实盘。等待控制台连接恢复。';
  $('#entry-current').textContent='页面状态已过期，以下条件为上次快照，不能确认当前入场条件';
  $('#entry-updated').textContent='等待本机控制台连接恢复；后台实际状态尚未确认';
  $('#entry-summary').textContent='展开上次入场条件（已过期）';
  $('#feed-overall').textContent='行情状态已过期';$('#feed-overall').className='badge blocked';
  $('#open-live').disabled=true;$('#live-confirm').disabled=true;
  if($('#live-dialog').open)$('#live-error').textContent='状态已过期，请恢复控制台连接后重新核对。';
}
function connectionText(p){return p?.mode==='auto'?'跟随系统':p?.mode==='direct'?'直连（忽略系统代理）':p?.proxyUrl||'未配置';}
function systemText(p){return p?.mode==='direct'?'未检测到静态代理 · 使用系统默认网络':p?.proxyUrl||'无法确定线路';}
function actualConnection(n){return n.active.mode==='auto'?'已暂停连接':n.automatic?'跟随系统 · '+systemText(n.active):connectionText(n.active);}
function networkFields(){
  const mode=$('#proxy-mode').value, manual=mode==='proxy';
  $('#manual-proxy').hidden=!manual;$('#proxy-url').disabled=!manual;$('#proxy-url').required=manual;
  $('#detect-network').hidden=mode!=='auto';
}
function rejectionSummary(d){
  const reason={market_changed:'已切场',subscription_changed:'盘口已重订阅',missing:'缺同侧盘口',stale:'盘口已过期',older:'收到更早的版本',unchanged:'本地盘口尚未更新'};
  const lines=[d.status==='updated'?`本地限价 ${d.cap} 内，发送前 ${d.beforeShares} 份 → 收到拒单时 ${d.availableShares} 份，本单 ${d.quantity} 份`:reason[d.reason]||(d.status==='no_update'?'收到拒单时本地尚无更新盘口':'收到拒单时缺少有效的同场盘口')];
  for(const [label,o] of [['发送前',d.send],['收到拒单时',d.response]]){
    if(!o)continue;
    const source={market_stream:'推送',clob_rest_snapshot:'完整快照'}[o.source]||'来源未知';
    lines.push(`${label} ${source}，卖一 ${o.bestAsk??'—'}`+(o.rawAgeUs!=null?`，原事件距当时 ${Math.round(o.rawAgeUs/1000)} ms`:'')+(o.receiptAgeUs!=null?`，接收距当时 ${Math.round(o.receiptAgeUs/1000)} ms`:''));
  }
  return lines.join(' · ')+'。仅供对照，撮合时盘口未知。';
}
function renderRecovery(){
  const box=$('#public-recovery'),history=$('#public-recovery-history-list'),r=state.feed.publicRecovery;
  if(!box||!history)return;box.replaceChildren();history.replaceChildren();if(!r)return;
  const labels={offline:'未启动',monitoring:'监控中',retrying:'连接失败，自动重试中',cooldown:'重试中，等待重建冷却',rebuilding:'正在关闭旧连接并重建',verifying:'已重建，等待新行情证据',recovered:'连接证据已恢复'};
  kv(box,'公共连接自动恢复',labels[r.status]||'检查中',['monitoring','recovered'].includes(r.status)?'positive':'warning');
  const c=state.feed.candles,last=c?.recent;
  if(c){
    kv(box,'已收盘分钟线',c.blocked?'发现缺口，暂停策略判断，等待补齐':c.lastEndUs?`最新收盘 ${time(c.lastEndUs)}`:'等待连续历史',c.blocked?'warning':'');
    if(last?.status)kv(box,'最近一次补线',`${last.message} · 从 ${time(last.firstMissingEndUs)} 起缺 ${last.missing} 根 · ${last.status==='reseeded'?'加载':'补齐'} ${last.filled} 根 · ${last.durationMs} ms`);
  }
  kv(box,'自动重建 / 已验证恢复',`${r.automaticAttempts||0} 次 / ${r.recoveries||0} 次（本次进程）`);
  if(r.failures?.length){const longest=Math.max(...r.failures.map(x=>x.durationSeconds||0));kv(box,'持续网络失败',`${longest} 秒；至少 ${r.failureThresholdSeconds} 秒且同一通道连续 ${r.minimumFailures} 次失败后重建`,'warning');}
  if(r.status==='cooldown')kv(box,'距下次允许重建',`${r.cooldownRemainingSeconds} 秒；期间继续普通重试`,'warning');
  if(r.awaitingEvidence)box.append(el('p','恢复证据未齐，禁止新增订单；原实例、档位与未决订单保留。','network-error'));
  const results={rebuilding:'重建中',verifying:'等待新证据',recovered:'连接证据恢复',failed:'仍未恢复，进入下一次重建',interrupted:'被手动重连替代',stopped:'进程停止时尚未恢复'};
  if(!r.recent?.length)empty(history,'本次进程尚无公共连接重建记录。');
  for(const item of [...(r.recent||[])].reverse()){
    const row=el('div',undefined,'network-channel');kv(row,item.scope==='book'?'仅重订阅盘口':item.source==='automatic'?'全部公共连接重建':'手动重连',results[item.result]||'检查中',item.result==='recovered'?'positive':'warning');
    kv(row,'原因',item.reason||item.reasonCode);kv(row,'开始时间',time(item.requestedUs));
    if(item.finishedUs)kv(row,'结束 / 持续时间',`${time(item.finishedUs)} / ${(item.durationMs/1000).toFixed(1)} 秒`);history.append(row);
  }
}
function renderStreamHealth(){
  const h=state.streamHealth||{},summary=$('#stream-summary'),box=$('#stream-metrics'),errors=$('#stream-errors');
  const rate=(v,n)=>n?`${(100*v/n).toFixed(1)}%`:'等待采样';
  const seconds=ms=>`${(ms/1000).toFixed(2)} 秒`;
  summary.textContent=`行情稳定性（10 分钟 / 30 分钟 / 1 小时） · 近 30 分钟${h.samples?`双侧有效 ${rate(h.valid,h.samples)} · 断线 ${h.disconnects} 次`:'等待采样'}`;
  box.replaceChildren();errors.replaceChildren();
  kv(box,'双侧盘口同时有效',h.samples?`${h.valid} / ${h.samples} 次`:'等待采样');
  kv(box,'推送中断 / 建连失败',`${h.disconnects||0} 次 / ${h.connectFailures||0} 次`);
  kv(box,'平均 / 最长恢复耗时',h.recoveries?`${seconds(h.averageMs)} / ${seconds(h.longestMs)}（${h.recoveries} 段）`:'暂无已恢复记录');
  kv(box,'完整快照采纳率',h.checks?`${rate(h.accepted,h.checks)}（${h.accepted}/${h.checks} 次，含被更新推送取代的请求）`:'暂无核验');
  kv(box,'实盘方向达标后数据受阻',`${h.blockedSeconds||0} 秒 · 其中 ${h.unsentRounds||0} 场尚未发单`,h.unsentRounds?'warning':'muted');
  const distribution=x=>x?.samples?`${[x.p50Us,x.p95Us,x.maxUs].map(us=>(us/1000).toFixed(2)).join(' / ')} ms（${x.samples} 个区间）`:'暂无可测样本';
  const q=h.scheduling;
  if(q){
    const row=el('div',undefined,'network-channel');
    row.append(el('strong','近 30 分钟 · 调度与入场检查'));
    kv(row,'每秒判断启动偏移',distribution(q.gridLag));
    kv(row,'校时任务启动迟到',distribution(q.clockLag));
    kv(row,'双源校时请求耗时',distribution(q.clockRequest));
    kv(row,'余额核对排队',distribution(q.walletQueue));
    kv(row,'实盘方向达标时未通过',`${q.blockedSamples} 次采样 · 校时或恢复 ${q.clockBlocks} · 盘口 ${q.bookBlocks} · 余额 ${q.walletBlocks}`);
    row.append(el('p','依次为中位数 / P95 / 最大值。判断偏移从应用整秒算起。校时启动迟到反映本机调度，双源请求耗时含代理与网络等待。一次采样可能有多个原因，不能按漏单笔数解读。','muted'));
    box.append(row);
  }
  for(const w of h.windows||[]){
    const row=el('div',undefined,'network-channel');
    row.append(el('strong',w.windowSeconds===600?'近 10 分钟':'近 1 小时'));
    kv(row,'双侧有效率',`${rate(w.valid,w.samples)} · ${w.samples} 次采样，另有计划休眠 ${w.standby} 次`);
    kv(row,'双侧纯推送 / 含 REST 核验',`${rate(w.wsOnly,w.samples)} / ${rate(w.restAssisted,w.samples)}`);
    kv(row,'卖盘增量来源延迟',distribution(w.sellDelay));
    kv(row,'本机单条处理耗时',distribution(w.processing));
    kv(row,'采样超时量',distribution(w.samplerLate));
    kv(row,'推送中断 / 建连失败 / 普通重试',`${w.disconnects} / ${w.connectFailures} / ${w.retries} 次`);
    kv(row,'积压重建 / 估计漏采',`${w.lagRebuilds} 次 / ${w.missingEstimate} 秒`);
    kv(row,'实盘方向达标后数据受阻',`${w.blockedSeconds} 秒 · 窗口内未见发送 ${w.unsentRounds} 场`);
    box.append(row);
  }
  if(h.windows?.length)box.append(el('p','近 10 分钟和 1 小时按本次运行统计，双侧纯推送与含 REST 核验的占比均以非休眠采样为分母。延迟和耗时按约每秒内最高值展示中位数 / P95 / 最大值。无卖盘增量不计延迟；采样超时量是实际间隔超过 1 秒的部分，不能单独证明网络或本机积压。','muted'));
  if(!h.recent?.length)empty(errors,'暂无连接异常记录。');
  for(const item of [...(h.recent||[])].reverse()){
    const row=el('div',undefined,'network-channel');
    kv(row,time(item.atUs),item.connected?'推送中断':'建连失败','warning');
    kv(row,'原因',item.failure+(item.closeCode?` · 对端关闭码 ${item.closeCode}`:''));
    kv(row,'计划重试等待',seconds(item.retryMs));
    kv(row,'恢复情况',item.result==='ended'?'本轮结束前未确认恢复':item.result==='recovered'?(item.durationMs!=null?`已恢复 · 本段共 ${seconds(item.durationMs)}`:'同一段中断，已恢复'):'等待双侧有效盘口');
    errors.append(row);
  }
}
function renderBookMinute(){
  const box=$('#book-minute');box.replaceChildren();
  for(const side of ['UP','DOWN']){
    const m=state.feed.bookMinute?.[side]||{},row=el('div',undefined,'network-channel');
    kv(row,`${side} 盘口有效率`,m.samples?`${(100*m.valid/m.samples).toFixed(1)}%（${m.valid}/${m.samples} 次）`:'等待采样');
    kv(row,'卖盘推送延迟 · 最近 / 最高',m.deltas?`${Math.round(m.lastDelayUs/1000)} / ${Math.round(m.maxDelayUs/1000)} ms（${m.deltas} 次）`:'暂无可测增量');
    kv(row,'完整快照 · 采纳 / 未采纳',`${m.accepted||0} / ${m.rejected||0} 次`);
    for(const [code,count] of Object.entries(m.reasons||{}))kv(row,`未采纳 ${count} 次`,m.reasonLabels?.[code]||code);
    box.append(row);
  }
}
function renderFeed(){
  renderStreamHealth();
  renderBookMinute();
  const p=$('#feed-status');p.replaceChildren();const sync=state.feed.timeSync;$('#reconnect-public').disabled=state.feed.status==='offline'||Boolean(state.network?.restartRequired||state.network?.applying);
  kv(p,'应用自动校时（不修改系统时间）',clockFailure(sync)||({synced:sync.applied?'已自动补偿':'误差在上限内',expired:'已过期',unsynced:'未就绪',skewed:'时钟偏差',unreliable:'校时证据不可靠'})[sync.status]||'未就绪',sync.status==='synced'?'positive':'warning');
  kv(p,'补偿后时间误差上界',sync.status==='synced'?`${Math.ceil((sync.uncertaintyUs||0)/1000)} ms / 上限 500 ms`:'未取得可靠测量，暂停新增订单');
  if(Number.isFinite(sync.scheduleLagUs))kv(p,'最近校时 · 启动迟到 / 请求耗时',`${(sync.scheduleLagUs/1000).toFixed(1)} / ${(sync.requestUs/1000).toFixed(1)} ms`);
  if(Number.isFinite(sync.estimatedOffsetUs))kv(p,'测得本机偏差',`约${sync.estimatedOffsetUs>=0?'慢':'快'} ${Math.round(Math.abs(sync.estimatedOffsetUs)/1000)} ms（区间 ${Math.floor(sync.offsetLowerUs/1000)} 至 ${Math.ceil(sync.offsetUpperUs/1000)} ms）`);
  if(sync.applied)kv(p,'应用内时间补偿',`${sync.compensationUs>=0?'+':''}${Math.round(sync.compensationUs/1000)} ms · ${sync.status==='synced'?'无需手动同步Windows':'沿用上次基准推进，当前校时未通过'}`);
  const guidance=$('#clock-guidance');guidance.hidden=state.feed.status==='offline'||sync.status==='synced';$('#clock-guidance-reason').textContent=sync.detail||'等待可靠的公开校时；未通过前禁止新增交易。';$('#clock-system-help').hidden=sync.reason!=='offset_limit';
  ['UP','DOWN'].forEach(side=>{
    const b=state.books[side],eventAge=b?(state.atUs-(b.rawSourceUs??b.sourceUs))/1000:null,eventTolerance=Math.min(500,(b?.clockUncertaintyUs||0)/1000),withinClock=eventAge!==null&&eventAge<0&&-eventAge<=eventTolerance&&sync.status==='synced';
    kv(p,`${side} 盘口事件年龄（非网速）`,eventAge===null?'等待行情':eventAge<0?`领先应用时钟 ${Math.ceil(-eventAge)} ms${withinClock?'（已计入校时误差）':''}`:`距上次事件 ${Math.round(eventAge)} ms`,eventAge!==null&&eventAge<0&&!withinClock?'warning':'muted');
    const check=state.feed.bookVerification?.[side];if(check?.status==='blocked')p.append(el('p',`${side} 最近完整核验未通过：${check.error||'等待重试'}${check.sourceOffsetUs>0?`（领先 ${Math.ceil(check.sourceOffsetUs/1000)} ms）`:''}`,'network-error'));
    if(check?.status==='superseded')kv(p,`${side} 完整快照核验`,check.reason||'本次快照未采纳','muted');
    if(!b){kv(p,`${side} 当前盘口有效性`,'等待完整盘口','warning');return;}
    const sourceAge=(state.atUs-b.sourceUs)/1000,received=(state.atUs-b.receivedUs)/1000,maxAge=Math.min(2000,(state.config.maxBookAgeUs||2000000)/1000),tolerance=Math.min(500,(b.clockUncertaintyUs||0)/1000),valid=sync.status==='synced'&&sourceAge>=-tolerance&&sourceAge<=maxAge&&received>=0&&received<=maxAge,verified=b.freshnessSource==='clob_rest_snapshot';
    const unavailable=sync.status!=='synced'?'等待可靠校时，当前盘口不可用于交易':sourceAge < -tolerance?'来源时间领先超限，等待核验':received<0?'本机时间跳变，等待新盘口':'有效证据已过期，等待核验';
    kv(p,`${side} 当前盘口有效性`,valid?(verified?'完整快照已核验':'近期推送可用'):unavailable,valid?'positive':'warning');
    kv(p,`${side} 最近采纳 / 完整核验`,received<0?`本机时间跳变 ${Math.ceil(-received)} ms`:`${Math.round(received)} ms前${verified&&Number.isFinite(b.verification?.rttUs)?` · 核验往返 ${Math.round(b.verification.rttUs/1000)} ms`:''}`,valid?'positive':'warning');
  });
  const samples=$('#clock-samples');samples.replaceChildren();if(!sync.samples?.length)empty(samples,'尚无校时样本，请开启公共行情后等待。');
  if(sync.rapidRecheck)kv(samples,'单源延迟后快速复测',(sync.rapidRecheck==='binance'?'Binance':'Polymarket')+' · '+(sync.status==='synced'?'通过':'未通过或已过期'));
  for(const sample of sync.samples||[]){const box=el('div',undefined,'network-channel'),label=sample.source==='binance'?'Binance':'Polymarket';kv(box,label,({ok:'通过',skewed:'测得原始偏差，等待合并校准',cached:'疑似缓存',slow:'请求过慢',clock_changed:'本机时间跳变',unavailable:'请求失败',invalid:'响应无效'})[sample.status]||'等待采样',sample.status==='ok'?'positive':'warning');if(sample.offsetUs!==undefined){const offset=sample.offsetUs/1000;kv(box,'服务端 − 本机',`${offset>=0?'+':''}${Math.round(offset)} ms（误差范围 ±${Math.ceil(sample.uncertaintyUs/1000)} ms）`);kv(box,'往返耗时 / 服务端精度',`${Math.round(sample.rttUs/1000)} ms / ${sample.precisionUs===1000000?'1秒':'1毫秒'}`);}if(sample.failureCode)kv(box,'请求失败类别',({timeout:'超时',proxy:'代理连接失败',connect:'无法连接',http:`HTTP ${sample.httpStatus||'错误'}`,format:'响应格式错误',unknown:'未分类网络错误'})[sample.failureCode]);if(sample.afterUs)kv(box,'本机采样时间',time(sample.afterUs));if(sample.cache?.ageSeconds!==undefined||sample.cache?.cacheStatus)kv(box,'响应缓存证据',`Age=${sample.cache.ageSeconds??'未提供'} / ${sample.cache.cacheStatus||'未提供'}`);samples.append(box);}

  const feeFresh=state.fee&&state.atUs-state.fee.atUs>=0&&state.atUs-state.fee.atUs<=30000000;kv(p,'真实费用参数',feeFresh?`${state.fee.rate} × [p(1−p)]^${state.fee.exponent}`:state.fee?'上次费用已过期，等待当前市场核验':'等待平台数据');
  if(state.feed.connectivity){kv(p,'公共连接诊断',state.feed.connectivity.message);if(state.feed.connectivity.needsAttention&&state.feed.status!=='offline')p.append(el('p',state.feed.connectivity.action,'network-error'));}
  const h=state.health||{},connected=h.binance?.status==='connected'&&h.polymarket_book?.status==='connected',failed=Object.values(h).some(v=>v.status==='reconnecting'||v.status==='blocked');
  const standby=h.polymarket_book?.status==='standby';
  kv(p,'公共行情',state.feed.status==='offline'?'离线，未启动公共连接':failed?'部分通道失败，正在重试':standby?standbyText(h.polymarket_book.phase):connected?'行情流已连接；新鲜度仍逐项核对':'正在连接 / 加载历史K线',(connected||standby)&&!failed?'positive':'warning');
  if(state.network)kv(p,'本次连接方式',state.network.problem||actualConnection(state.network),state.network.problem?'warning':'');
  const health=$('#feed-health');health.replaceChildren();
  if(state.feed.status!=='offline')for(const [key,label]of Object.entries({clock_sync:'公开校时',binance:'Binance行情 / K线',polymarket_book:'Polymarket市场 / 盘口',polymarket_settlement:'官方结算查询',polymarket_fee:'真实费率核验'})){
    const v=h[key],row=el('div',undefined,'network-channel');
    if(v?.status==='standby'){kv(row,label,standbyText(v.phase));health.append(row);continue;}
    kv(row,label,({ready:'已就绪',connected:'已连接',connecting:'连接中',reconnecting:'失败，等待重试',blocked:'未通过',idle:'当前无需查询，未据此判定联网'})[v?.status]||'等待首条结果',v?.status==='ready'||v?.status==='connected'?'positive':'warning');
    if(v?.phase)kv(row,'当前阶段',({clock_request:'公开校时请求',seed_candles:'加载已收盘K线',market_lookup:'查询当前五分钟市场',fee_metadata:'查询当前市场费用',stream_connect:'建立行情流连接',stream_receive:'接收行情流',settlement_query:'核验官方结算',waiting:'等待下一次检查'})[v.phase]||'等待');if(v?.error&&v.status!=='idle')row.append(el('p',v.error,'network-error'));if(v?.lastSuccessUs)kv(row,'最近成功响应',time(v.lastSuccessUs));if(v?.consecutiveFailures)kv(row,'连续失败 / 尝试次数',`${v.consecutiveFailures} / ${v.attempts||'—'}`);if(v?.nextRetryUs&&v.nextRetryUs>state.atUs)kv(row,'计划重试',`${Math.ceil((v.nextRetryUs-state.atUs)/1e6)} 秒后`);health.append(row);
  }
  const gates=$('#gates');gates.replaceChildren();(state.gates.length?state.gates:['执行条件已通过；仍需明确开启实盘']).forEach(x=>gates.append(el('li',x)));
  renderRecovery();
}
function reviewLabel(policy){
  return ({final:'只在发送前复查',entry:'只查入场深度，交平台 FOK 判断'})[policy.depthReview]||'签名前和发送前都查';
}
function renderExecution(){
  const p=$('#execution-status'),t=$('#execution-timings'),x=state.execution;p.replaceChildren();t.replaceChildren();
  const d=state.executionDiagnostics;
  if(d){kv(p,'执行质量记录',d.complete===false?'记录不完整，请查看诊断':d.status==='ready'?'正在积累新增数据':'等待诊断就绪',d.complete===false?'warning':'');if(d.error)p.append(el('p',d.error,'network-error'));kv(p,'诊断说明','独立索引；不改变交易和倍投。纸上程序关联本机V2日志后可展开查看。');}
  if(!x){empty(p,'当前版本尚无耗时证据');return;}
  const m=x.metadata||{};kv(p,'公开市场参数预热',({waiting:'等待当前市场',loading:'正在查询公开参数',ready:'已预热（发送前仍重新核验）',expired:'已过期，等待刷新',conflict:'参数冲突，等待重查',failed:'查询失败，冷缓存走SDK原校验',unavailable:'当前通道不支持'})[m.status]||'等待');
  if(Number.isInteger(m.ageUs))kv(p,'预热参数年龄',`${(m.ageUs/1e6).toFixed(1)} 秒`);
  kv(p,'调度方式','独立发送通道 / 账户核对通道 / 公开参数通道');
  if(!x.sampleCount){empty(t,'尚无发送意图耗时样本；观察模式不会产生真实发送数据。');return;}
  const names={recognitionToQueueUs:'识别至入队',queueUs:'发送排队',signReviewUs:'签名前核验及持久化',signLoadUs:'其中：签前等锁及读取',prepareUs:'准备与签名（含重查）',metadataRefreshUs:'其中：公开参数重查',finalReviewUs:'最终核验及持久化',finalLoadUs:'其中：最终等锁及读取',recognitionToBlockUs:'识别至本地拦截',recognitionToSendUs:'识别至调用发送',httpResponseUs:'发送调用至收到响应',recognitionToResponseUs:'识别至收到响应'};
  const ms=v=>Number.isInteger(v)?`${(v/1000).toFixed(1)} ms`:'—';
  table(t,['阶段','最近样本','P50','P95 / 样本数'],Object.entries(names).map(([k,label])=>{const a=x.statistics[k];return[label,ms(x.latest?.durations?.[k]),ms(a?.p50Us),a?`${ms(a.p95Us)} / ${a.samples}`:'—'];}),'等待测量');
  t.append(el('p',`最近结果：${({pending:'尚未完成',acknowledged:'已收到下单响应，成交另行核对',rejected:'发送前拦截或平台拒绝',unknown:'发送结果未知，冻结并对账',abandoned:'已取消未发送'})[x.latest?.outcome]||'等待'}。统计取本地最近最多100份样本，缺失阶段显示 —；旧版本订单不会补造耗时。`,'muted'));
}
function renderMarket(){
  const p=$('#market');p.replaceChildren();const m=state.market;
  if(!m){empty(p,'等待 Polymarket 当前场次；公共连接失败时会自动重试');$('#remaining').textContent='尚未取得当前场次';return;}
  const current=m.startUs<=state.atUs&&state.atUs<m.endUs;
  $('#remaining').textContent=current?`剩余 ${Math.ceil((m.endUs-state.atUs)/1e6)} 秒`:'上一场已结束，等待当前场次';
  const info=el('div',undefined,'market-info');info.append(el('span',current?'BTC / 5 MIN':'上一场记录 · 当前不可交易','eyebrow'),el('strong',m.question),el('small',`${time(m.startUs)} — ${time(m.endUs)}`),el('small',m.slug));
  if(!current)info.append(el('p','尚未加载当前市场。校时、市场查询或代理节点失败会连带阻断盘口和费用；请查看公共连接诊断。','network-error'));
  p.append(info);['UP','DOWN'].forEach(side=>{const b=current?state.books[side]:null,box=el('div',undefined,`book ${side==='DOWN'?'down':''}`);box.append(el('span',side,'tag'),el('strong',b?.asks?.[0]?Number(b.asks[0][0]).toFixed(3):'—'),el('small',b?.asks?.[0]?`卖一深度 ${money(b.asks[0][1])} 份`:'等待当前市场完整盘口'));p.append(box);});
}
function receiptDetails(info){
  const box=el('details');
  box.append(el('summary',`脱敏回执 · ${info.httpStatus?'HTTP '+info.httpStatus:'未取得 HTTP 状态'} · ${info.message}`));
  if(info.reason==='post_only_mode')box.append(el('p','平台暂不接受主动吃单。本单已拒绝，不计输赢，不重试。原先已开启的实盘会继续监控新机会。','muted'));
  if(info.httpStatus===503&&info.version===3&&info.body?.code==='[已隐藏]')box.append(el('p','旧版没有保存完整错误码。仅凭 503 不能确定是否成交，请核对原账户。','warning'));
  if(info.body?.code&&info.body.code!=='[已隐藏]')box.append(el('p',`平台错误码：${info.body.code}`));
  if(Number.isInteger(info.body?.retry_after_seconds))box.append(el('p',`平台建议等待：${info.body.retry_after_seconds} 秒`));
  box.append(el('pre',JSON.stringify(info,null,2)));
  return box;
}
const ledgerTip=el('div',undefined,'ledger-tooltip');
ledgerTip.hidden=true;ledgerTip.setAttribute('role','tooltip');document.body.append(ledgerTip);
const hideLedgerTip=()=>{ledgerTip.hidden=true;};
addEventListener('scroll',hideLedgerTip,true);addEventListener('resize',hideLedgerTip);
addEventListener('keydown',e=>{if(e.key==='Escape')hideLedgerTip();});
function compactStatus(key,label,content,alert=false){
  const box=el('details',undefined,'ledger-status'),summary=el('summary',label,alert?'ledger-warn':'');
  box.id='status-'+key;box.open=!!document.getElementById(box.id)?.open;
  summary.setAttribute('aria-label',`${label}，点击查看详情`);
  function show(){
    if(box.open)return;
    ledgerTip.textContent=[...content.children].map(c=>c.querySelector('summary')?.textContent||c.textContent).join('\n');
    ledgerTip.hidden=false;
    const r=summary.getBoundingClientRect(),t=ledgerTip.getBoundingClientRect();
    ledgerTip.style.left=Math.max(8,Math.min(r.left,innerWidth-t.width-12))+'px';
    ledgerTip.style.top=Math.max(8,r.bottom+t.height+12<innerHeight?r.bottom+6:r.top-t.height-6)+'px';
  }
  summary.onmouseenter=summary.onfocus=show;
  summary.onmouseleave=summary.onblur=summary.onclick=hideLedgerTip;
  box.append(summary,content);return box;
}
let feeSubmit=null;
function feeProgress(o){
  const n=o.reconciliation;
  if(feeSubmit?.id===o.id&&feeSubmit.previous===JSON.stringify(n))return feeSubmit;
  if(!n||(!n.code?.startsWith('fee_review')&&!['reviewing','review_failed'].includes(n.code)))return null;
  const busy=['queued','running'].includes(n.status),failed=n.status==='failed';
  const message=n.code==='review_failed'?'上次复核失败，旧版未记录具体步骤和状态码。'+n.message:n.message;
  return {busy,failed,message:`${time(n.atUs)} · ${message}`};
}
function reviewFacts(o){
  const facts=[],d=o.localDepth,r=o.metadataReview;
  if(d?.cap!=null){
    facts.push(`本地复查 · 卖一 ${d.bestAsk??'无'} · 限价 ${d.cap} 内 ${d.availableShares} 份 · 本单 ${d.quantity} 份`);
    if(d.requiredBudget!=null)facts.push(`可承接 ${d.availableBudget} U，需 ${d.requiredBudget} U`);
    if(d.requiredShares!=null)facts.push(`需至少 ${d.requiredShares} 份`);
    if(d.receiptAgeUs!=null)facts.push(`盘口接收距复查 ${(d.receiptAgeUs/1000).toFixed(1)} ms`);
  }
  if(r){
    const result=({verified:'重查一致',failed:'查询失败',blocked:'重新校验未通过',conflict:'重查仍冲突',unverified:'准备失败',rechecking:'核验中'})[r.result]||'待核实';
    facts.push('公开参数：'+result);
    for(const [key,name] of Object.entries({tickSize:'价格步长',rate:'费率',exponent:'费用指数'})){
      const x=r.differences?.[key],y=r.remaining?.[key];
      if(x)facts.push(`${name} 缓存 ${x.cached} / 预期 ${x.expected}${y?' / 重查 '+y.cached:''}`);
    }
  }
  return facts;
}
function orderRecoveryCell(o,act,pos,prefix=''){
  const local=({SIGN_GATE_REJECTED:'本地 · 签名前拦截',PREPARE_REJECTED:'本地 · 准备失败',SEND_GATE_REJECTED:'本地 · 发送前拦截'})[o.rejectStage];
  const box=idCell(o.remoteId,`${statusNames[o.status]||o.status}${o.reason?' · '+o.reason:''}`);
  if(local)box.append(el('p',local+'，未发送至平台。','warning'));
  const facts=reviewFacts(o),dur=o.executionTiming?.durations;
  for(const [key,name] of Object.entries({recognitionToBlockUs:'识别至拦截',recognitionToSendUs:'识别至调用发送',signLoadUs:'签前等锁及读取',prepareUs:'准备与签名',metadataRefreshUs:'其中参数重查',finalLoadUs:'发送前等锁及读取',httpResponseUs:'发送调用往返'})){
    if(dur?.[key]!=null)facts.push(name+' '+(dur[key]/1000).toFixed(1)+' ms');
  }
  if(facts.length)box.append(el('p',facts.join(' · '),'muted'));
  box.append(el('p',`本地订单 ${o.id} · 实例 ${o.instanceId} · ${o.market.slug}`,'muted'));
  box.append(el('p',`创建意图 ${time(o.createdUs)} · 开仓 ${time(o.openedUs)} · 结算 ${time(o.resolvedUs)}`,'muted'));
  box.append(el('p',`含费预算 ${money(o.budget)} U · 冻结 ${money(o.reserve)} U · 限价 ${money(o.cap)}`,'muted'));
  if(pos)box.append(el('p',pos.status==='OPEN'?'持仓等待官方结算':`官方结算${pos.won?'胜':'负'} · 兑付 ${money(pos.payout)} U · ${pos.collateralStatus||''}`));
  if(pos&&Number(o.confirmedQuantity)>0){
    const principal=Number(o.confirmedCost)-Number(pos.fee);
    const reserve=Number(o.budget)-Number(o.execution?.principal);
    box.append(el('p',`成交本金 ${money(principal)} U · 均价 ${money(principal/Number(o.confirmedQuantity))} · 估算手续费 ${money(pos.fee)} U${Number.isFinite(reserve)?' · 原预留 '+money(reserve)+' U':''}`,'muted'));
  }
  if(o.feeReviewed&&o.reconciliation?.code!=='fee_reviewed')box.append(el('p','旧版费用已复核，原成交和损益已保留。','muted'));
  if(o.feeReviewBlock){
    const issue=o.feeReviewBlock;
    box.append(el('p',`复核阻断 [${issue.code}] ${issue.message}`,'error-text'));
    box.append(el('p',`原预算 ${o.budget} U · 确认成本 ${o.confirmedCost} U · 确认份额 ${o.confirmedQuantity} · 估算手续费 ${pos?.fee??'待核实'} U`,'muted'));
    act.append(button('查看复核原因',()=>{const details=document.getElementById('status-'+prefix+'order-'+o.id);if(details)details.open=true;},'quiet'));
  }
  if(o.feeReview){
    const r=o.feeReview;
    if(Number(r.principalTail)>0)box.append(el('p',`明细计算本金 ${r.principal} U，微小尾差仅用于判定能否复核，原账目保留。`,'muted'));
    box.append(el('p',`旧版费用超出预算 ${money(r.excess)} U，已暂停新增交易。按本单费率重新计算，含费预算为 ${money(r.newBudget)} U。`,'error-text'));
    box.append(el('p',r.settled?'请恢复原账户，核实官网成交和扣款后复核。':'等待官方结算后可复核。','muted'));
    if(r.settled){
      const progress=feeProgress(o);
      const review=button(progress?.busy?'复核中…':'复核旧版手续费',async()=>{
      if(!confirm(`${time(o.createdUs)} · ${o.side} · ${o.market.slug}\n原预算 ${o.budget} U，记账成本 ${o.confirmedCost} U，含估算手续费 ${r.fee} U。\n已核实原账户的成交和扣款一致？程序将只读核对订单、成交、余额和挂单。若原单返回 404 或空值，将按成交编号和市场交叉核验。证据不足时保持暂停。\n通过后仅解除本次费用停机，保留账目，仍为观察模式。`))return;
      feeSubmit={id:o.id,previous:JSON.stringify(o.reconciliation),busy:true,message:'正在提交只读复核…'};
      renderOrders();
      try{
        await api('/api/orders/review-fee',{orderId:o.id,fingerprint:r.fingerprint,confirmation:'已核实原账户成交与扣款，复核旧版手续费'});
        feeSubmit=null;
      }catch(e){
        feeSubmit={...feeSubmit,busy:false,failed:true,message:`复核请求未确认 · ${e.message}`};
      }
      await refresh();renderOrders();
      },'quiet');
      review.disabled=!!progress?.busy;
      act.append(review);
      if(progress)act.append(el('div',progress.failed?'复核失败，详见上方':progress.message,progress.failed?'error-text':'muted'));
    }
  }
  if(o.reconciliation){const r=o.reconciliation;box.append(el('p',`最近核对 ${time(r.atUs)}：${r.message}`,r.status==='failed'?'error-text':'muted'));}
  const d=o.sendLiquidity;
  if(d?.availableBudget&&!d.quantity)box.append(el('p',`发送前本地快照 · 限价 ${d.cap} · 限价内可承接 ${d.availableBudget} U · 本单预算 ${d.budget} U`,'muted'));
  if(d?.advisoryOnly)box.append(el('p','此次发送仅记录最新深度，整单成交由平台 FOK 判断。','muted'));
  if(d?.quantity)box.append(el('p',`发送前本地快照 · 限价 ${d.cap} · 限价内共 ${d.availableShares} 份 · 本单 ${d.quantity} 份`,'muted'));
  if(o.rejectionCode==='fok_not_filled'){
    const r=o.rejectionDepth;
    box.append(el('p','平台明确零成交，已释放本单冻结，档位不变。'+(o.manualTest?'试单不重发。':'本次拒单不会停止监控。同场重试按原设置执行。'),'muted'));
    if(r)box.append(el('p',rejectionSummary(r),'muted'));
  }
  if(o.receipt){
    const detail=receiptDetails(o.receipt);
    detail.open=!!document.getElementById(prefix+'receipt-'+o.id)?.open;detail.id=prefix+'receipt-'+o.id;box.append(detail);
  }
  if(o.reviewConflict)box.append(el('p','复核发现同市场活动，保持冻结，请核实远端订单 ID。','warning'));
  if(o.legacyReview){
    const manual=o.legacyReview.kind==='manual_v1';
    const fok=o.legacyReview.kind==='fok_not_filled';
    const masked503=o.legacyReview.kind==='masked_503';
    const label=masked503?'复核旧版503':manual?'复核旧版试单':fok?'复核历史FOK拒单':'复核历史金额拒单';
    const confirmation=masked503?'确认原账户无此单成交和扣款，复核旧版503':manual?'确认原账户无此试单成交和扣款，复核旧版试单':fok?'确认平台无此单成交或扣款，复核历史FOK拒单':'确认平台无此单成交，复核历史金额拒单';
    if(masked503)box.append(el('p','旧版 503 原因无法还原。请在本场结束后保持观察模式，恢复原账户，核对成交、持仓及资金流水。只有确认本单未成交且未扣款，才可点「复核旧版503」。','warning'));
    else box.append(el('p',manual?'旧版未保存完整回执。请等本场结束，核实原账户的订单、成交和资金记录。只有确认本单未成交且未扣款，才可复核。':fok?'旧回执提示限价内无法整单成交。请等本场结束，在原账户核实无本单成交和扣款，再点下方专门复核。通过后需手动开启实盘。':'旧金额拒单可专门复核，需要原账户及你确认平台无成交，空查询不会自动解冻。','muted'));
    act.append(button(label,async()=>{
      if(!confirm(`${label} · ${time(o.createdUs)} · ${o.side} · ${o.market.slug} · 冻结 ${money(o.reserve)} U\n请在原账户核对平台成交和资金记录。只读查询有冲突或失败时保持冻结。通过后只释放本单冻结，不推进档位、不重发，不开启实盘。确认已核实本单无成交、无扣款？`))return;
      await action('/api/orders/review-legacy-rejection',{orderId:o.id,confirmation},'已提交历史拒单复核，结果见本订单核对进度。完成前保持冻结。');
    },'quiet'));
  }
  const alert=o.feeReviewBlock||o.feeReview||o.integrityIssue||o.reviewConflict||o.status==='UNKNOWN';
  const progress=o.feeReview&&feeProgress(o);
  const label=o.feeReviewBlock?'超预算 · 暂不可复核':progress?.busy?'已成交 · 复核中':progress?.failed?'已成交 · 复核失败':o.feeReview?(o.feeReview.settled?'已成交 · 费用待复核':'已成交 · 等待结算'):o.feeReviewed?.orderLookup?'已成交 · 交叉复核通过':o.feeReviewed?'已成交 · 已复核':o.integrityIssue?'成交异常':o.status==='UNKNOWN'?'待核对':statusNames[o.status]||o.status;
  const stage=local||(o.reviewedLocally?'历史 · 人工复核':null)||(o.status==='REJECTED'&&o.rejectionCode?(o.rejectionCode==='fok_not_filled'?'平台 · FOK 零成交':'平台 · 拒绝'):null);
  return compactStatus(prefix+'order-'+o.id,!alert&&stage?stage:label,box,alert);
}
let manualPreview=null, manualBusy=false;
let depthRequest=0,depthTimer,manualContext;
const testLimit=()=>$('#test-cap-mode').value==='custom'?{customCap:$('#test-price').value.trim()}:{};
function resetTestLimit(){
  $('#test-cap-mode').value='strategy';$('#test-price').value='';
  $('#test-price-field').hidden=$('#test-custom-note').hidden=true;
  depthRequest++;$('#test-depth').replaceChildren();$('#test-depth-time').textContent='';
}
async function refreshTestDepth(){
  if(!state||document.hidden||!$('#manual-panel').open||$('[data-page="orders"]').hidden)return;
  const id=++depthRequest,limit=testLimit(),box=$('#test-depth'),stamp=$('#test-depth-time');
  if(!state.active||stateStale||limit.customCap===''){
    box.replaceChildren();stamp.textContent=stateStale?'等待本机状态更新':!state.active?'请先激活策略':'填写最高买入价后查看两侧深度。';return;
  }
  if(limit.customCap!==undefined&&!/^0?\.[0-9]{1,4}$/.test(limit.customCap)){
    box.replaceChildren();stamp.textContent='请填写 0 与 1 之间的价格，最多四位小数。';return;
  }
  try{
    const {result:r}=await api('/api/orders/test-depth',limit,3000);
    if(id!==depthRequest)return;
    if(!r.market||r.market!==state.market?.slug){box.replaceChildren();stamp.textContent='等待当前场次盘口';return;}
    stamp.textContent=`${time(r.atUs)} · ${r.rows[0].amountMode==='principal'?'本金 1 U，费用另计':'1 U 含费'} · 仅检查盘口及订单规则，点击预检核对账户与风控。`;
    table(box,['方向','卖一','试单限价','限价内累计','需至少','盘口判断'],r.rows.map(d=>{
      const available=d.availableShares==null?'—':`${d.eligibleLevels} 档 / ${money(d.availableShares)} 份`+(d.availableBudget!=null?` · ${money(d.availableBudget)} U`:'');
      const need=d.requiredShares!=null?`${money(d.requiredShares)} 份`:d.requiredBudget!=null?`${money(d.requiredBudget)} U`:'—';
      const result=el('span',d.message+(d.code==='custom_tick'?` ${d.tickSize}`:'')+(d.minimumWarning?' · 低于最低份额，仅提示':''),d.code==='passed'&&!d.minimumWarning?'positive':'');
      return [d.side,d.bestAsk,d.cap,available,need,result];
    }));
  }catch(error){if(id===depthRequest){box.replaceChildren();stamp.textContent=error.message;}}
}
function changeTestLimit(){
  const custom=$('#test-cap-mode').value==='custom';
  $('#test-price-field').hidden=$('#test-custom-note').hidden=!custom;
  if(!custom)$('#test-price').value='';
  depthRequest++;$('#test-depth').replaceChildren();$('#test-depth-time').textContent='正在更新盘口…';
  $('#test-feedback').dataset.result='';clearTimeout(depthTimer);depthTimer=setTimeout(refreshTestDepth,200);
  renderManual();
}
$('#test-cap-mode').onchange=changeTestLimit;$('#test-price').oninput=changeTestLimit;
addEventListener('hashchange',()=>{if(location.hash!=='#orders')resetTestLimit();else refreshTestDepth();});
document.addEventListener('visibilitychange',refreshTestDepth);
$('#manual-panel').addEventListener('toggle',()=>{if($('#manual-panel').open)refreshTestDepth();else resetTestLimit();});
function renderManual(){
  const blocked=stateStale?'等待本机状态更新':state.liveEnabled?'请先暂停自动实盘':!state.liveAllowed?'请用 Start-Live.cmd 启动，保持自动实盘暂停':!state.active?'请先选择策略实例':null;
  for(const id of ['#test-cap-mode','#test-price'])$(id).disabled=manualBusy||Boolean(manualPreview);
  for(const id of ['#test-up','#test-down'])$(id).disabled=Boolean(blocked||manualBusy);
  const hint=$('#test-feedback');
  hint.textContent=blocked||hint.dataset.result||'预检会检查余额、授权、盘口、签名金额和费用上限。';
  const last=[...state.orders].reverse().find(o=>o.manualTest),result=$('#test-last');
  result.hidden=!last;
  if(last){
    const position=state.positions.find(p=>p.orderId===last.id);
    const summary=last.status==='UNKNOWN'?'结果未知，冻结中。请核对订单，勿重复发送':last.rejectionCode==='fok_not_filled'?'平台已响应，限价内未整单成交':last.reason||statusNames[last.status]||last.status;
    const pnl=position?.status==='RESOLVED'?` · 已结算 ${money(position.pnl)} U`:'';
    result.textContent=`最近试单 ${time(last.createdUs)} · ${last.side} · ${summary} · 已确认 ${money(last.confirmedQuantity)} 份 / ${money(last.confirmedCost)} U${pnl}`;
  }
  if(!manualPreview)return;
  const stale=blocked||state.market?.slug!==manualPreview.market||performance.now()>=manualPreview.expires;
  $('#test-submit').disabled=Boolean(stale||manualBusy||$('#test-form').elements.confirmation.value!=='确认真实试单');
  $('#test-error').textContent=stale?'预检已失效，请关闭后重新预检。':'';
}
async function previewManual(side){
  if(manualBusy||stateStale)return;
  const hint=$('#test-feedback');
  manualBusy=true;hint.dataset.result=`正在预检 ${side}…`;renderManual();
  try{
    const start=performance.now(),p=(await api('/api/orders/test-preview',{side,...testLimit()})).result;
    manualPreview={...p,expires:start+p.ttl*1000};
    $('#test-form').reset();$('#test-heading').textContent=`真实买入 ${p.side} · 单次 FOK`;
    const review=$('#test-review');review.replaceChildren();
    kv(review,'当前市场',p.market);kv(review,'结束时间（北京）',time(p.endUs));
    kv(review,'试单限价',p.capMode==='custom'?`自定义 ${p.cap}（策略 ${p.strategyCap}）`:`跟随策略 ${p.cap}`);
    kv(review,'预检时卖一',p.bestAsk??'—');
    if(p.capMode==='custom'&&Number(p.cap)>Number(p.strategyCap))review.append(el('p','本次允许高于策略限价买入，请核对价格。','notice danger'));
    kv(review,'金额口径',p.amountMode==='principal'?'本金 1 U，费用另计':'含费总预算 1 U');
    kv(review,'签名本金 / 费用空间',`${p.principal} / ${p.feeReserve} U`);
    kv(review,'含费风控预算',`${p.budget} U`);kv(review,'限价 / 签名份额',`${p.cap} / ${p.shares} 份`);
    review.append(el('p','成交价低于限价时，实际买到的份额可能更多。已按每单位本金的费用上限预留，未使用的部分不计入成本。','muted'));
    review.append(el('p',p.liquidity,'muted'));
    for(const text of p.warnings)review.append(el('p',text,'notice'));
    hint.dataset.result=`${side} 已预检，未发送。确认有效期 ${p.ttl} 秒。`;
    $('#test-dialog').showModal();
  }catch(error){hint.dataset.result=`${side} 预检未通过 · ${error.message}`;}
  finally{manualBusy=false;renderManual();}
}
$('#test-up').onclick=()=>previewManual('UP');$('#test-down').onclick=()=>previewManual('DOWN');
$('#test-close').onclick=()=>$('#test-dialog').close();
$('#test-dialog').onclose=()=>{
  if(manualPreview)$('#test-feedback').dataset.result='已取消本次试单，未发送。限价已恢复为跟随策略。';
  manualPreview=null;resetTestLimit();renderManual();refreshTestDepth();
};
$('#test-form').oninput=renderManual;
$('#test-form').onsubmit=async event=>{
  event.preventDefault();renderManual();
  if(!manualPreview||$('#test-submit').disabled)return;
  const token=manualPreview.token,confirmation=event.target.elements.confirmation.value;
  manualBusy=true;manualPreview=null;$('#test-submit').disabled=true;$('#test-dialog').close();
  const hint=$('#test-feedback');hint.dataset.result='正在提交单笔试单，请勿重复操作。';renderManual();
  try{
    await api('/api/orders/test-submit',{token,confirmation});
    hint.dataset.result='已排队，实际结果以订单状态和确认成交为准。';
  }catch(error){hint.dataset.result=`${error.message} 请先核对下方订单记录。`;}
  finally{manualBusy=false;await refresh();renderManual();}
};
let lastLedger;
function renderOrders(){
  const context=JSON.stringify([state.active,state.market?.slug,state.liveEnabled]);
  if(context!==manualContext){
    if(manualContext!==undefined){resetTestLimit();$('#test-feedback').dataset.result='';}
    manualContext=context;
  }
  renderManual();refreshTestDepth();const note=$('#order-recovery');const feeOrder=state.orders.find(o=>o.feeReview);
  note.textContent=feeOrder?`该笔成交的记账成本超过原预算约 ${money(feeOrder.feeReview.excess)} U，已暂停新增交易。${feeOrder.feeReview.settled?'恢复原账户后，请在下方核对该笔成交并点击「复核旧版手续费」。':'等待该笔官方结算后可复核。'}`:state.halted||state.accountRecovery?.message||'';
  const blocked=state.orders.find(o=>o.feeReviewBlock);
  note.classList.toggle('danger',!!state.halted);
  const progress=feeOrder&&feeProgress(feeOrder);
  if(progress)note.textContent=`原订单已成交，新增交易仍暂停。${progress.message}`;
  if(blocked){
    const issue=blocked.feeReviewBlock;
    note.textContent=`已暂停新增交易。${time(blocked.createdUs)} 订单暂不可复核 [${issue.code}] ${issue.message} 点击「查看复核原因」核对明细。`;
  }
  note.hidden=!state.halted&&!state.accountRecovery?.sameAccountRequired;
  const ledger=JSON.stringify([state.orders,state.positions,progress]);
  if(ledger===lastLedger)return;
  hideLedgerTip();lastLedger=ledger;
  window.orderLedger?.changed();
  const select=$('#unknown-select'),old=select.value;select.replaceChildren();state.orders.filter(o=>o.status==='UNKNOWN'&&!o.remoteId).forEach(o=>{const opt=el('option',`${short(o.id)} · ${o.side}`);opt.value=o.id;select.append(opt);});$('#bind-panel').hidden=!select.children.length;if(!select.children.length){const opt=el('option','没有待关联订单');opt.value='';select.append(opt);}if([...select.options].some(o=>o.value===old))select.value=old;}
function renderInstances(){table($('#instances'),['实例','策略包','状态','真实档位','已实现损益','恢复'],[...state.instances].reverse().map(i=>[idCell(i.id,time(i.createdUs)),short(i.contentHash),i.status==='active'?'当前实例':'已归档',i.account.failureStopped?'11档失败已停止':`${i.account.step+1} 档`,`${money(i.account.pnl)} U`,button('继续此实例',()=>action('/api/activate',{contentHash:i.contentHash,instanceId:i.id},'已恢复观察；档位、未完成轮次和全局限制保留。'))]),'激活策略后创建实例。');}
const trafficLabels={polymarket:'Polymarket 盘口推送',binance:'Binance 逐笔与 K 线推送',books:'完整盘口核验',candles:'历史 K 线',clock:'公开校时',market:'市场、费率与结算',account:'账户与订单',metadata:'其他 SDK 请求'};
function downloadSize(bytes){
  const i=Math.min(4,Math.floor(Math.log10(Math.max(bytes,1))/3));
  return `${(bytes/1000**i).toLocaleString('zh-CN',{maximumFractionDigits:i?2:0})} ${['B','KB','MB','GB','TB'][i]}`;
}
function standbyText(reason){return (reason==='filled'?'本场已成交':'本场入场时间已过')+'，省流中，下一场恢复推送';}
$('#book-savings').addEventListener('click',async()=>{
  const button=$('#book-savings'),enabled=!state.bookSavings;
  button.disabled=true;
  try{await action('/api/network/book-savings',{enabled},enabled?'已开启盘口省流':'已关闭省流，恢复全程推送');}
  finally{button.disabled=false;}
});
function renderTraffic(t){
  const panel=$('#traffic-panel'),link=$('#traffic-shortcut');panel.hidden=link.hidden=!t;if(!t)return;
  const rows=Object.entries(t.sources).sort((a,b)=>b[1].todayBytes-a[1].todayBytes);
  const rate=downloadSize(t.bytesPerSecond)+'/s';
  link.textContent=`今日下载 ${downloadSize(t.todayBytes)} · 近 ${t.seconds} 秒 ${rate} · 查看明细 ›`;
  $('#traffic-day').textContent=t.day+' 北京时间';
  const uninterrupted=currentBundle()?.continuousBooks===true||currentBundle()?.strategy.definition?.gapReset===true;
  $('#book-savings').hidden=$('#book-savings-help').hidden=uninterrupted;
  $('#book-savings').textContent=state.bookSavings?'关闭盘口省流':'开启盘口省流';
  const compression=t.bookCompression===true?'已启用压缩':t.bookCompression===false?'未协商到压缩':'待连接';
  const current=uninterrupted?'当前策略断档会重置，保持全程推送':t.standbyReason?standbyText(t.standbyReason):state.bookSavings?'自动省流已开启':'全程推送';
  $('#book-savings-state').textContent=`${current} · 本次累计暂停推送 ${t.standbySeconds} 秒 · 最近一次盘口连接${compression}`;
  const stats=$('#traffic-summary');stats.replaceChildren();
  for(const [label,value] of [['今日累计',downloadSize(t.todayBytes)],['本次启动',downloadSize(t.sessionBytes)],[`近 ${t.seconds} 秒均速`,rate],['按此速度运行 24 小时',t.projectedDayBytes===null?'采样中':downloadSize(t.projectedDayBytes)]]){
    const item=el('div');item.append(el('span',label,'muted'),el('strong',value));stats.append(item);
  }
  const warn=$('#traffic-warning');warn.hidden=!(t.partial||t.saveError);
  warn.textContent=t.saveError?'统计保存失败，重启后今日用量可能不完整。':'历史统计未能完整读取，今日仅显示可用记录。';
  $('#traffic-details summary').textContent=t.todayBytes?`今日最多 · ${trafficLabels[rows[0][0]]} ${Math.round(rows[0][1].todayBytes*100/t.todayBytes)}% · 查看明细`:'查看各来源用量和次数';
  table($('#traffic-sources'),['来源','今日下载','占比','近况均速','今日消息 / 响应'],rows.map(([k,r])=>[trafficLabels[k],downloadSize(r.todayBytes),t.todayBytes?(100*r.todayBytes/t.todayBytes).toFixed(1)+'%':'—',downloadSize(r.bytesPerSecond)+'/s',r.todayCount.toLocaleString('zh-CN')+(['binance','polymarket'].includes(k)?' 条':' 次')]),'暂无下载');
}
$('#traffic-shortcut').addEventListener('click',()=>requestAnimationFrame(()=>{
  $('#traffic-details').open=true;$('#traffic-panel').scrollIntoView({block:'start'});
}));
function renderNetwork(){
  renderTraffic(state.traffic);
  const n=state.network,form=$('#network-form');$('#network-panel').hidden=!n;if(!n)return;
  const current=$('#network-current');current.replaceChildren();kv(current,'当前线路',actualConnection(n));
  if(n.saved.mode!==(n.automatic?'auto':n.active.mode)||n.restartRequired||n.startupOverride)kv(current,'下次启动配置',connectionText(n.saved));
  kv(current,'持续公共行情',n.publicEnabled?'已允许，逐通道状态见运行概览':'未启动；请用Start-Observe.cmd启动行情');
  kv(current,'本次配置来源',({default:'默认值',saved:'本地已保存配置',cli:'启动参数覆盖',environment:'ARB_V2_PROXY环境变量覆盖'})[n.source]||n.source);
  if(n.startupOverride)current.append(el('p','启动参数或ARB_V2_PROXY优先于页面保存值。要使用页面配置，请在下次启动时移除原代理覆盖。','warning'));
  if(!networkDirty&&!form.contains(document.activeElement)){form.elements.mode.value=n.saved.mode;form.elements.proxyUrl.value=n.saved.proxyUrl||'';}
  networkFields();
  const restart=$('#network-restart');restart.hidden=!n.restartRequired&&!n.applying&&!n.problem;
  restart.textContent=n.restartRequired?'已保存，尚未生效。请退出应用后重新启动，重启前禁止新增订单。':n.problem||(n.applying?'实盘已暂停，等待在途请求结束后自动重连。':'');
  const d=n.diagnostic,box=$('#network-diagnostic');box.replaceChildren();$('#test-network').disabled=d?.status==='running';$('#test-network').textContent=d?.status==='running'?'正在测试连接…':'测试连接';
  if(d){box.append(el('h3',({running:'正在测试公开接口…',passed:'连接测试通过',failed:'连接测试未全部通过'})[d.status]));box.append(el('p',`本次测试：${d.automatic?systemText(d.profile):connectionText(d.profile)}。测试不代表账户可用、已订阅市场或可以成交。`,'muted'));
    for(const r of d.results){const row=el('div',undefined,'network-channel');kv(row,r.label,`${r.status==='ok'?'通过':'失败'} · ${r.latencyMs} ms`,r.status==='ok'?'positive':'warning');row.append(el('p',r.detail,r.status==='ok'?'muted':'network-error'));box.append(row);}if(d.error)box.append(el('p',d.error,'network-error'));
  }
}
let configOwner, draftRevision=0;
function currentBundle(){
  const active=state.instances.find(i=>i.id===state.active);
  return active&&state.bundles.find(b=>b.contentHash===active.contentHash);
}
function configOptions(form){
  const fields=form.elements, once=state.executionPolicy?.firstSubmissionOnly===true;
  function show(field,enabled){
    const control=fields.namedItem(field);
    control.closest('label').hidden=!enabled;
    control.disabled=!enabled;
  }
  const auto=fields.capitalMode.value==='auto';
  for(const name of ['allocation','maxOrder','maxExposure','maxDailyLoss','maxDrawdown'])show(name,!auto);
  $('#suggest-config').hidden=auto;
  $('#capital-help').textContent=auto?'按平台余额和授权中较小的一项计算，可使用全部可用资金。追加资金或提高授权后，风险额度也可能增加。资金不足时不缩单、不跳档。需限制日亏等金额，请选自定义。':fields.capitalMode.value==='full'?'保存时要求限额覆盖完整计划，实际仍受余额、深度和网络限制。':'自行指定五项上限。下一笔全损会超过任一上限时，不再下单。';
  $('#execution-brief').textContent=once?'每场最多发送一次，平台拒单后不重发':'本地未发与平台零成交分开处理';
  $('#apply-execution').hidden=!state.active||!state.executionDefaults;
  show('localBookRecheck',true);
  show('fokRetryEnabled',!once);
  const retry=!once&&fields.fokRetryEnabled.value==='true';
  for(const name of ['fokMaxRetries','fokRetryIntervalMs','fokRetryWindowMs'])show(name,retry);
  $('#retry-explanation').hidden=!retry;
  show('maxDepthUsagePct',fields.depthHeadroomEnabled.value==='true');
}
function renderConfig(){
  const form=$('#config-form'),b=currentBundle(),switched=configOwner!==state.active;
  if(switched){
    $('#config-preview').replaceChildren();
    $('#config-draft-status').textContent=configDirty?'策略已切换，未保存的旧草稿未带入。':'';
    configDirty=false;configOwner=state.active;draftRevision++;
  }
  if(switched||(!configDirty&&!form.contains(document.activeElement))){
    for(const [k,v] of Object.entries({depthReview:'both',localBookRecheck:false,...state.config})){
      const input=form.elements.namedItem(k);if(input)input.value=v??'';
    }
  }
  const fixed=b?.sizing.mode==='fixed',once=state.executionPolicy?.firstSubmissionOnly===true;
  $('#config-context').textContent=b?b.strategy.id+' · '+(fixed?'固定金额':'11 档倍投'):'未激活策略 · 新实例默认配置';
  $('#config-rules').textContent=once?'每场最多向平台发送一次。等待结算后的余额复核不消耗机会，零成交不重试、不升档。':
    b?'金额模式由导入包确定。可设置成交要求和硬限额。':'激活后按策略显示可用选项，才能预检和预填资金计划。';
  $('#config-base-label').textContent=fixed?'每笔金额 / U':'首档金额 / U';
  $('#config-probe').textContent=once?'直接检查当前档的完整深度。':b?'原始首个 1U 理论信号保持不变。':'';
  $('#preview-config').disabled=$('#suggest-config').disabled=!b;
  configOptions(form);
}
function configPayload(){
  const payload=Object.fromEntries(new FormData($('#config-form')));
  // Don't overwrite common defaults when only the capital of a restored instance changes.
  const saved={depthReview:'both',localBookRecheck:false,...state.config};
  for(const key of Object.keys(state.executionDefaults||{})){
    if(payload[key]===String(saved[key]))delete payload[key];
  }
  return {...payload,expectedInstanceId:configOwner};
}
function renderSettings(){renderCredentialSetup();renderConfig();const c=$('#credentials');c.replaceChildren();const cn={PRIVATE_KEY:'签名私钥',API_KEY:'API Key',API_SECRET:'API Secret',API_PASSPHRASE:'API Passphrase',WALLET:'交易钱包'};Object.entries(state.credentialStatus).forEach(([k,v])=>kv(c,cn[k]||k,v?'已在本机进程配置':'未配置',v?'positive':'warning'));const a=$('#account-status');a.replaceChildren();kv(a,'账户只读核对',accountSummary());kv(a,'上次成功',time(state.accountHealth?.lastSuccessUs));kv(a,'连续失败',`${state.accountHealth?.consecutiveFailures||0} 次`);kv(a,'可用授权额度',walletValid()?`${money(state.wallet.allowance)} U`:'等待有效快照');kv(a,'进程实盘入口',state.liveAllowed?'可申请开启':'未启用（--allow-live）');if(state.wallet.externalOrders?.length)kv(a,'外部订单',`${state.wallet.externalOrders.length} 笔，需先处理`,'warning');$('#runtime-info').textContent=JSON.stringify({core:state.core,transport:state.transport,session:state.session,config:state.config},null,2);}
function eventExplanation(event, parent){
  const d=event.details||{};
  if(['ACCOUNT_READ_FAILED','ACCOUNT_READER_RESET','ACCOUNT_READ_RECOVERED'].includes(event.type)){
    if(d.message)parent.append(el('p',d.message));
    parent.append(el('p',accountFacts(d),'muted'));
  }else if(event.type==='MANUAL_PREVIEW'){
    parent.append(el('p',`手动试单 ${d.side} · ${d.outcome==='ready'?'预检通过':'预检未通过'} · 未发送 · ${d.capMode==='custom'?'自定义':'策略'}限价 ${d.cap??'—'} · 卖一 ${d.bestAsk??'—'} · 限价内 ${d.availableShares??'—'} 份`));
  }else if(event.type==='ENTRY_CHECK'){
    parent.append(el('p',`${d.mode==='live'?'实盘':'观察'}实际判断：${d.reason||d.label||'详情暂不可用'}`));
    parent.append(el('p',`本档金额 ${d.budget??'—'} U（${d.amountMode==='principal'?'签名本金，手续费另计':'含费总上限'}） · 最低份额：${d.minOrderPolicy==='venue'?'仅提示，平台最终判断':d.minOrderPolicy==='strict'?'本地严格拦截':'未记录'} · 第 ${d.level??'—'} 档`,'muted'));
    for(const c of d.preflight||[]){
      const numbers=c.shares!==undefined?`本金 ${c.principal} U / 编码 ${c.shares} 份 / 元数据最小 ${c.minShares} 份${c.feeReserve!==undefined?` / 手续费预留 ${c.feeReserve} U / 总风险 ${c.budget} U`:''}`:'尚无可编码的完整报价';
      parent.append(el('p',`${c.side}候选预检：${c.allowed?'本地通过':c.code==='minimum'?'最低份额拦截':c.code==='depth'?'深度不足':'未通过'}；${numbers}${c.minimumWarning?'；最低份额仅警告，不阻止本地尝试':''}`,c.allowed?'muted':'warning'));
    }
    parent.append(el('p',`候选预检不代表策略已触发或订单已发送。同类原因累计 ${d.samples??1} 次检查，起始 ${time(d.sinceUs)}。`,'muted'));
  }else if(event.type==='DATA_GAP'){
    parent.append(el('p',d.causeLabel||'旧版只记录连续性中断，未保存具体来源，不能反推是网络还是盘口问题。','warning'));
    if(d.durationUs!==undefined)parent.append(el('p',`持续 / 间隔 ${(d.durationUs/1e6).toFixed(1)} 秒。未决订单继续核对；轮次是否重置遵循策略gapReset。`,'muted'));
    if(d.firstUnavailable){const f=d.firstUnavailable;parent.append(el('p',`首次不可用：校时 ${f.clockStatus}；UP ${f.books?.UP?.fresh?'新鲜':'缺失或过期'}；DOWN ${f.books?.DOWN?.fresh?'新鲜':'缺失或过期'}。`));}
  }else if(event.type==='ORDER_ACK'&&d.status==='REJECTED'&&d.rejectionCode==='fok_not_filled'){
    parent.append(el('p','撮合时限价内无法整单成交，平台已拒绝。零成交，不计输赢，不推进档位。'));
  }else if(event.type==='ORDER_ACK'&&d.rejectionCode==='market_buy_minimum'){
    const r=d.rejectionEvidence||{};
    parent.append(el('p',d.reason||'平台明确拒绝：费前买入本金低于最低金额。','warning'));
    if(r.principal!==undefined&&r.minimumPrincipal!==undefined)parent.append(el('p',`平台金额校验：费前本金 ${r.principal} U，要求至少 ${r.minimumPrincipal} U。预算是含费总上限；本次明确零成交，不推进档位。`));
  }else if(d.reason||d.reasons){parent.append(el('p',d.reason||d.reasons.join('；')));}
}
async function loadEvents({older=false}={}){
  if(older&&eventLoading)return;eventLoading=true;
  const requestId=++eventRequestId,view=$('#event-view').value;
  try{const before=older&&eventBefore?`&beforeSeq=${eventBefore}`:'',events=await api(`/api/events?view=${view}&limit=20${before}`),p=$('#events');
    if(requestId!==eventRequestId||view!==$('#event-view').value)return;
    if(!older){p.replaceChildren();eventBefore=null;}p.classList.remove('empty');
    const labels={ACCOUNT_READ_FAILED:'账户核对失败',ACCOUNT_READER_RESET:'已释放旧查询连接，等待重新核对',ACCOUNT_READ_RECOVERED:'账户核对已恢复',WALLET_SAMPLE_SUPERSEDED:'余额快照已丢弃',LIVE_CLOCK_SUSPENDED:'校时异常，实盘暂时挂起',LIVE_CLOCK_RESUMED:'校时与执行复核通过，实盘已恢复',PUBLIC_FEED_RECOVERY_STARTED:'公共行情开始重连',PUBLIC_FEED_RECOVERY_RESULT:'公共行情重连结果',ORDER_RECONCILE_STATUS:'订单核对进度',ORDER_LEGACY_REJECTION_REVIEWED:'历史拒单已复核',CREDENTIALS_RESTORED:'原账户凭据已恢复',ENTRY_CHECK:'入场检查',DATA_GAP:'数据连续性中断',ATTEMPT:'策略生成入场意图',PROBE_SEEN:'首次1U理论探测',OBSERVED_INTENT:'观察到机会（未发送）',RISK_REJECTED:'账户或风控拦截',EXECUTION_RULE_REJECTED:'本地订单约束拦截',RESIZE_REJECTED:'当前档位扩额深度不足',SIGN_GATE_REJECTED:'签名前复查拦截',SEND_GATE_REJECTED:'发送前复查拦截',PREPARE_REJECTED:'签名准备失败',ORDER_ACK:'平台订单回执',ORDER_INTENT:'本地订单意图',ORDER_SUBMITTING:'订单开始发送',LIVE_STOPPED:'实盘已停止',LIVE_ENABLED:'明确开启实盘',LIVE_PAUSED:'暂停请求',APPLICATION_CLOCK_ANCHORED:'应用时间基准已锚定',PROCESS_STARTED:'进程启动（默认观察）',WALLET_RECONCILED:'余额核对完成',ORDER_UNKNOWN:'订单结果未知，等待对账'};
    for(const v of events){const row=el('div',undefined,'event'),stamp=el('time',time(v.atUs)),detail=el('details'),d=v.details||{},hint=v.type==='ENTRY_CHECK'?` · ${d.mode==='live'?'实盘':'观察'} · ${d.label||'检查记录'}`:v.type==='ORDER_ACK'?` · ${statusNames[d.status]||d.status||'待核对'}`:'',title=el('summary',`${labels[v.type]||v.type}${hint} · #${v.seq}`);detail.append(title);eventExplanation(v,detail);const raw=el('details');raw.append(el('summary','技术详情 JSON'),el('pre',JSON.stringify(v.details,null,2)));detail.append(raw);row.append(stamp,detail);p.append(row);}
    if(events.length)eventBefore=events.at(-1).seq;
    if(!p.childElementCount)p.append(el('p','此分类暂无记录；旧版普通等待未独立记录，更新后开始积累。可切换分类查看已有历史。','empty'));
    $('#older-events').hidden=events.length<20;eventsLoaded=true;eventPaged=older;
  }catch(e){if(requestId===eventRequestId)notify(e.message,true);}finally{if(requestId===eventRequestId)eventLoading=false;}
}
function renderLiveControl(){
  const c=state.liveControl,p=$('#live-control');p.replaceChildren();if(!c){p.textContent='当前版本尚无独立启停说明，请查看重要审计事件';return;}
  if(c.clockHold){const h=c.clockHold;p.append(el('strong',`从 ${time(h.sinceUs)} 起连续挂起 ${elapsedText(h.durationUs)} · 校时 ${h.passed}/${h.required}`),el('p',h.stage==='clock'?'校时通过后仍需复核行情、账户和风险。':h.reason),el('p','授权仍有效，复核通过后自动继续。手动暂停、重连公共行情或保存代理会回到观察。'));}
  else if(c.enabled&&state.readiness.blockingCount){
    const labels=state.readiness.blockers.map(v=>v.label).join('、');
    p.append(el('strong','实盘授权仍有效，暂不下单。'),el('p','等待通过：'+labels+'。通过后自动继续监控，无需重复开启。'));
  }
  else if(c.enabled)p.append(el('strong','实盘运行中，等待有效入场机会。'));
  else p.append(el('strong',c.current?.code==='clock_reanchored'?'校时保护触发时间':c.current?.message||'当前为观察模式'),el('span',c.current?.atUs?` · ${time(c.current.atUs)}`:''));
  const resumed=c.lastResume;
  if(c.enabled&&resumed?.currentSession){
    const duration=resumed.durationUs==null?'':' · 挂起 '+elapsedText(resumed.durationUs);
    p.append(el('p','本次授权最近自动恢复：'+time(resumed.atUs)+duration+'。只等新机会，不补发旧单。','muted'));
  }
  if(!c.enabled&&c.current?.code&&c.current.code!=='unknown')p.append(el('p','当前未授权，联网后也不会自动开启。请按提示核对，再手动开启实盘。'));
  if(c.lastStop&&c.lastStop.atUs!==c.current?.atUs){const last=c.lastStop;p.append(el('p',`最近回到观察的记录：${time(last.atUs)} · ${last.message} · 代码 ${last.code}${last.evidence==='legacy_event'?'（旧版事件证据）':''}`,'muted'));}
  p.append(el('p','断网导致校时挂起时，连续两次校时通过后还要复核行情、账户和风控。时间调整达到 1 秒、幅度无法核实、订单结果未知或进程重启时须手动开启。','muted'));
}

function selectSettings(key){
  document.querySelectorAll('[data-settings]').forEach(p=>p.hidden=p.dataset.settings!==key);
  document.querySelectorAll('[data-tab]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.tab===key)));
}
document.querySelectorAll('[data-tab]').forEach(b=>b.onclick=()=>selectSettings(b.dataset.tab));
document.addEventListener('click',e=>{
  const a=e.target.closest('a[href="#settings"]');if(!a)return;
  const network=['traffic-shortcut','network-shortcut'].includes(a.id);
  selectSettings(network?'network':a.dataset.settingsTarget||'account');
});
function renderLicense(){
  const l=state.license,p=$('#license-panel');if(!l)return;
  if(p.hidden){p.hidden=false;p.open=l.expires==null;$('#license-device').value=l.device;
    $('#bundle-file').accept='.enc,.strategy.enc';$('.import-panel p').textContent='仅支持签名加密的 .strategy.enc 文件（最大 256 KiB）。保留真实策略 ID 和指纹，便于对照。';}
  const due=l.expires?new Date(l.expires*1000).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false})+' 北京时间':'';
  const status=l.active?(l.expires?'有效至 '+due:'永久有效'):l.finishing?'已到期 · 仅限原轮次收尾':l.expires?'已到期 · 停止新单':'等待激活';
  $('#license-summary').textContent='设备授权 · '+status+(l.reminder?' · '+l.days+' 天内到期':'')+'　激活 / 续期';
  $('#finish-notice').hidden=l.consent;$('#finish-consent').required=!l.consent;
}
$('#license-copy').onclick=async()=>{try{await navigator.clipboard.writeText($('#license-device').value);notify('设备码已复制');}catch{$('#license-device').select();notify('请手动复制选中的设备码。');}};
$('#license-form').onsubmit=async e=>{e.preventDefault();const field=$('#license-code'),msg=$('#license-result');try{await api('/api/license',{code:field.value});field.value='';msg.textContent='授权已更新，原账本与实盘开关保持不变。';await refresh();}catch(err){msg.textContent=err.message;}};
function render(){renderLicense();$('#app-version').textContent=state.version;const active=state.instances.find(i=>i.id===state.active);const held=state.liveEnabled&&Boolean(state.liveControl?.clockHold||state.readiness.blockingCount),stopped=!state.liveEnabled&&state.liveControl?.current?.evidence==='recorded_transition';
  const mode=held?'实盘暂时挂起':state.liveEnabled?'实盘运行中':stopped?'实盘已停止':'观察模式';
  $('#mode').textContent=mode;$('#mode').dataset.phase=held?'hold':state.liveEnabled?'running':stopped?'stopped':'observe';$('#mode').classList.toggle('live',state.liveEnabled&&!held);$('#hero-label').textContent=mode;$('#balance').textContent=state.capital?.projection.platformAvailable==null?'—':`${money(state.capital.projection.platformAvailable)} U`;$('#wallet-age').textContent=walletValid()?`核对于 ${time(state.wallet.atUs)}`:accountSummary();$('#reserved').textContent=`${money(state.reserve)} U`;$('#exposure').textContent=`${money(state.exposure)} U`;$('#pnl').textContent=`${money(state.pnl)} U`;$('#pnl').className=Number(state.pnl)<0?'negative':Number(state.pnl)>0?'positive':'';$('#clock').textContent=time(state.atUs);$('#last-update').textContent=`状态更新 ${time(state.atUs)}`;$('#core-short').textContent=state.core.ready?'共享核心已连接':'共享核心未就绪';$('#open-live').disabled=state.liveEnabled||Boolean(state.network?.restartRequired||state.network?.applying);renderStrategy(active);renderLiveControl();renderReadiness();renderFeed();renderExecution();renderMarket();renderOrders();renderInstances();renderSettings();renderNetwork();renderCapital($('#capital-plan'),state.capital,'已保存资金计划');renderAccounting();const libraryDigest=state.bundles.map(b=>b.contentHash).join(',');if($('#bundle-list').dataset.digest!==libraryDigest){renderBundles();$('#bundle-list').dataset.digest=libraryDigest;}}

function modeLabel(c){return {auto:'按可用资金自动分档',full:'完整资金计划',custom:'自定义硬限额'}[c.capitalMode]||'自定义硬限额';}
function coverageText(c,platform=false){
  if(c.plan.failureStopped)return '已停止，无第12笔';
  if(c.coverageWaiting)return '未结交易核对后重算';
  if(!c.plan.amountsReady)return '等待费率和价格步长';
  const level=platform?c.platformThroughLevel:c.coverageThroughLevel;
  if(level==null)return '等待读取平台余额与授权';
  const estimate=c.projection.walletFresh?'':'（仅本地估算）';
  if(level<c.plan.currentLevel)return '当前档无法覆盖'+estimate;
  if(c.plan.maxLevels===1)return '可覆盖下一笔'+estimate;
  return '至第 '+level+' 档'+(platform?'':' · 累计 '+money(c.coverageWorst)+' U')+estimate;
}
function stopText(c){
  const s=c.coverageStop;
  if(!s)return '';
  const why=Number(s.shortfall)>0?'平台可用资金还差 '+money(s.shortfall)+' U':s.reason;
  return (c.plan.maxLevels===1?'下一笔':'第 '+s.level+' 档')+'需 '+money(s.budget)+' U'+
    (s.level===c.plan.currentLevel?'':'，从当前档累计需 '+money(s.required)+' U')+'，'+why+'。';
}
function renderCapital(parent,c,title){
  parent.replaceChildren();if(!c){empty(parent,'激活策略后生成资金计划');return;}
  parent.append(el('h3',title));const summary=el('div',undefined,'rules');
  const auto=c.capitalMode==='auto';
  kv(summary,'当前方案',modeLabel(c));
  kv(summary,'平台可用（余额与授权取低、扣冻结）',c.projection.walletFresh?money(c.projection.platformAvailable)+' U':'待核对');
  kv(summary,'仅按平台可用资金',coverageText(c,true));
  kv(summary,'计入风控后（假设后续全损）',coverageText(c));
  kv(summary,'金额口径',c.plan.amountMode==='principal'?'各档本金固定，手续费另外预留':'本档金额为含费总上限');
  if(c.executionPolicy){const p=c.executionPolicy;kv(summary,'订单成交要求','FOK整单成交或零成交，允许限价内跨档');kv(summary,'自动单深度复查',reviewLabel(p));kv(summary,'额外盘口余量',p.depthHeadroomEnabled?`开启，占用上限${p.maxDepthUsagePct}%（含费）`:'关闭，仅检查限价内完整深度');kv(summary,'最低份额',p.minOrderPolicy==='venue'?'仅提示，允许尝试，由平台最终判断':'本地严格校验');kv(summary,'明确零成交后重试',p.firstSubmissionOnly?'T121 每场最多发送一次，零成交不重试':p.fokRetryEnabled?`最多${p.fokMaxRetries}次（不含首次），间隔${p.fokRetryIntervalMs}ms，原机会${p.fokRetryWindowMs}ms内`:'关闭，本场同方向只试一次');}
  kv(summary,'首档设定 / 最大单笔总风险',`${money(c.plan.baseAmount)} / ${money(c.plan.maxOrder)} U`);
  if(c.plan.amountMode==='principal'){kv(summary,'整轮本金 / 手续费预留',`${money(c.plan.principalRound)} / ${c.plan.amountsReady?money(c.plan.feeReserveRound):'待核验'} U`);kv(summary,'下一笔本金 / 手续费预留',`${money(c.plan.nextPrincipal??c.plan.nextAmount)} / ${c.plan.amountsReady?money(c.plan.nextFeeReserve):'待核验'} U`);}
  kv(summary,c.plan.maxLevels===11?'完整11笔最坏累计':'单笔含费预算',`${money(c.plan.fullRound)} U`);
  kv(summary,'当前 / 下一笔',c.plan.failureStopped?'第11档失败停止':`第${c.plan.currentLevel}档 / ${money(c.plan.nextBudget)} U`);
  kv(summary,'剩余最坏需求（含下一单）',`${money(c.plan.remainingWorst)} U`);
  if(!auto)kv(summary,'静态限额兼容',!c.plan.amountsReady?'等待手续费与tick':c.plan.fullCompatible?'全部档位兼容（仍须逐单核验）':`从第${c.plan.firstBlockedLevel}档起受限`);
  kv(summary,'下一单全损后日净亏 / 回撤',`${money(c.projection.projectedDailyLoss)} / ${money(c.projection.projectedDrawdown)} U`);
  kv(summary,'UTC日 / 北京窗口',`${c.projection.dayUtc} / 08:00 至次日08:00`);parent.append(summary);
  const reasons=auto?[stopText(c)].filter(Boolean):[...c.plan.conflicts.map(v=>v.message),...c.projection.issues.map(v=>v.message),...c.coverageBlocked.map(v=>v.message)];
  if(auto)parent.append(el('p','按核对结果动态计算，最多使用全部可用资金。资金不足不缩单、不跳档；补足后重新核对，仍需符合策略入场条件。','muted'));
  if(reasons.length){const list=el('ul',undefined,'warning');[...new Set(reasons)].forEach(v=>list.append(el('li',v)));parent.append(list);}
  parent.append(el('p',c.plan.meaning,'muted'));if(c.executionPreview){parent.append(el('h3','下一笔真实订单检查（不代表入场信号）'));c.executionPreview.forEach(v=>parent.append(el('p',`${v.side}：${v.allowed?'本地执行检查通过，平台仍可拒绝':'不可执行'} · ${v.message}`,v.allowed?'muted':'warning')));}const wrap=el('div',undefined,'table-wrap');
  table(wrap,['档位',c.plan.amountMode==='principal'?'本金 / 费用预留 / 总风险 U':'含费预算 / U','全损累计 / U',auto?'按当前资金':'按已填硬限额'],c.plan.levels.map(v=>[`${v.level} 档`,c.plan.amountMode==='principal'?`${money(v.principal??v.nominalAmount)} / ${c.plan.amountsReady?money(v.feeReserve):'待核验'} / ${money(v.budget)}`:money(v.budget),money(v.cumulative),!c.plan.amountsReady?'费用待核验':auto?(c.plan.failureStopped?'已停止':v.level<c.plan.currentLevel?'已过档':c.coverageThroughLevel==null?'待核对':v.level<=c.coverageThroughLevel?'可覆盖':'不足'):v.blockingLabels.length?v.blockingLabels.join('、')+'不足':'兼容']),'');parent.append(wrap);
  if(c.executionPolicy)kv(summary,'未发送时复判',c.executionPolicy.localBookRecheck?'开启，仅未发送时可再尝试一次':'关闭');
  if(c.executionPolicy?.firstSubmissionOnly)parent.append(el('p','T121：窗口到期保留档位。判断中断超过 10 秒或跳场会清窗口并结束当前轮；已有未决或持仓先对账。','muted'));
  else parent.append(el('p','暂停或网络中断后保留未完成轮次；先核对UNKNOWN与持仓，再恢复原实例并明确开启。gapReset仍按导入策略定义执行。','muted'));
}
function renderAccounting(){
  const box=$('#money-breakdown'),cycle=$('#cycle-summary');box.replaceChildren();cycle.replaceChildren();const c=state.capital;if(!c){empty(box,'激活策略后展示账户与资金口径');empty(cycle,'暂无轮次');return;}
  const p=c.projection;for(const [label,value]of [['实例账面现金（含未核验兑付权益）',p.instanceBookCash],['实例扣冻结后账面额度',p.instanceAvailable],['全局剩余分配池',p.globalRemaining],['平台余额快照',p.platformBalance],['平台授权额度',p.allowance],['平台余额与授权扣冻结后',p.platformAvailable],['未决剩余冻结',p.reserve],['已确认未结持仓成本',p.positionRisk],['赢单应收累计（到账/赎回待核验）',p.receivable],['全部实例已实现损益',p.totalPnl]])kv(box,label,`${money(value)} U`);
  kv(cycle,'当前未完成轮次',short(c.cycle.id));kv(cycle,'本轮实际投入（含费用）',`${money(c.cycle.invested)} U`);kv(cycle,'其中实际费用',`${money(c.cycle.fees)} U`);kv(cycle,'本轮已结算损益',`${money(c.cycle.pnl)} U`);kv(cycle,'已赢并重置轮次累计净收益',`${money(c.cycle.completedPnl)} U`);kv(cycle,'当前实例全部截止损益',`${money(c.cycle.totalPnl)} U`);kv(cycle,'当前实例负收益赢轮数',String(c.cycle.negativeWinCycles));
  table($('#negative-cycles'),['实例 / 轮次','结束时间','实际含费投入','赢后轮次净损益'],state.cycles.filter(v=>v.negativeWin).map(v=>[idCell(v.instanceId,short(v.id)),time(v.createdUs),v.invested===null?'旧版未记录':`${money(v.invested)} U`,`${money(v.pnl)} U`]),'最近轮次中暂无“赢后仍净亏”记录。');
}

async function refresh(){if(refreshBusy)return;refreshBusy=true;try{state=await api('/api/state');csrf=state.csrf;lastStateReceivedAt=performance.now();stateStale=false;$('#connection-error').hidden=true;render();if(!eventsLoaded)await loadEvents();}catch(e){markStateStale();}finally{refreshBusy=false;}}
$('#bundle-file').addEventListener('change',async e=>{const file=e.target.files[0];if(!file)return;if(file.size>262144){notify('文件超过256KiB上限。',true);e.target.value='';return;}try{const text=await file.text();const r=await fetch('/api/import',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':csrf},body:text});const value=await r.json();if(!r.ok)throw Error(value.error);notify('策略包校验通过，请选择激活。');await refresh();await loadEvents();}catch(err){notify(err.message,true);}e.target.value='';});
$('#pause').addEventListener('click',()=>action('/api/live/pause',{},'新增真实下单已暂停；已有订单和持仓继续核对。'));
$('#sync-wallet').addEventListener('click',()=>action('/api/wallet/sync',{},'已安排只读余额核对，请查看审计事件及账户状态。'));
$('#sync-orders').addEventListener('click',async()=>{if(!state)return;for(const o of state.orders.filter(o=>openStates.has(o.status)))await action('/api/orders/reconcile',{orderId:o.id},'已提交核对；请查看各笔订单的核对进度。');});
$('#refresh-events').addEventListener('click',()=>loadEvents());
$('#event-view').addEventListener('change',()=>loadEvents());
$('#older-events').addEventListener('click',()=>loadEvents({older:true}));
$('#config-form').addEventListener('input',()=>{configDirty=true;draftRevision++;$('#config-draft-status').textContent='草稿未保存；自动刷新不会覆盖。请预检并审阅后保存。';$('#config-preview').replaceChildren();});
$('#config-form').addEventListener('change',e=>{
  configDirty=true;
  configOptions(e.currentTarget);
  const fields=e.currentTarget.elements;
  if(['depthHeadroomEnabled','depthReview'].includes(e.target.name)&&fields.depthHeadroomEnabled.value==='true'&&fields.depthReview.value!=='both'){
    fields.depthReview.value='both';
    $('#config-draft-status').textContent='额外盘口余量已开启，草稿使用两次复查。只查入场需先关闭额外余量，再选择复查方式。';
  }
});
async function previewDraft(suggest){
  const revision=++draftRevision;
  try{
    const preview=async()=> (await api('/api/config/preview',configPayload())).result;
    let c=await preview();if(revision!==draftRevision)return;
    if(suggest){
      if(!c.suggestionAvailable)throw Error(c.suggestionUnavailableReason);
      for(const [k,v]of Object.entries(c.suggestedConfig)){
        const input=$('#config-form').elements.namedItem(k);if(input&&!input.disabled)input.value=v??'';
      }
      configDirty=true;
      $('#config-draft-status').textContent='已预填建议，尚未保存。请核对提高的每项金额；保存不会开启实盘。';
      c=await preview();if(revision!==draftRevision)return;
    }
    renderCapital($('#config-preview'),c,suggest?'完整计划建议草稿（未保存）':'草稿预检（未保存）');
  }catch(e){if(revision===draftRevision)notify(e.message,true);}
}
$('#apply-execution').addEventListener('click',()=>{
  const form=$('#config-form');
  for(const [key,value] of Object.entries(state.executionDefaults)){
    if(state.executionPolicy?.firstSubmissionOnly&&key.startsWith('fok'))continue;
    const control=form.elements.namedItem(key);if(control)control.value=String(value);
  }
  configOptions(form);form.dispatchEvent(new Event('input'));
  $('#config-draft-status').textContent='已套用通用下单设置，仅修改草稿，请核对后保存。';
});
$('#preview-config').addEventListener('click',()=>previewDraft(false));
$('#suggest-config').addEventListener('click',()=>previewDraft(true));
$('#config-form').addEventListener('submit',async e=>{
  e.preventDefault();const revision=++draftRevision;
  try{
    const payload=configPayload();
    if(payload.capitalMode==='auto'&&state.config.capitalMode!=='auto'&&
       !confirm('改为自动分档后，原五项手动上限不再生效，可使用全部可用资金。余额或授权增加时，风险额度也可能增加。确认保存？'))return;
    await api('/api/config',payload);
    if(revision===draftRevision){
      configDirty=false;$('#config-draft-status').textContent='配置已保存；真实交易仍需明确开启。';
      $('#config-preview').replaceChildren();notify('配置已保存，版本、哈希与轮次已记入审计。');
    }
    await refresh();await loadEvents();
  }catch(err){notify(err.message,true);}
});
function networkDraft(){const form=$('#network-form');return {mode:form.elements.mode.value,proxyUrl:form.elements.mode.value==='proxy'?form.elements.proxyUrl.value:null};}
$('#network-shortcut').addEventListener('click',()=>requestAnimationFrame(()=>$('#network-panel').scrollIntoView({block:'start'})));
$('#network-form').addEventListener('input',()=>{networkDirty=true;$('#network-form-status').textContent='所填连接尚未保存。可先测试，再保存切换。';});
$('#network-form').addEventListener('change',()=>{networkDirty=true;networkFields();});
$('#reconnect-public').addEventListener('click',async()=>{const b=$('#reconnect-public');b.disabled=true;try{await api('/api/network/reconnect',{});notify('已关闭实盘新增发送并安排公共行情重连；原实例、档位和未决账本保留。连接恢复后仍需重新审阅并明确开启实盘。');await refresh();await loadEvents();}catch(e){notify(e.message,true);}finally{b.disabled=state?.feed.status==='offline'||Boolean(state?.network?.restartRequired||state?.network?.applying);}});
$('#detect-network').addEventListener('click',async()=>{
  const button=$('#detect-network'),status=$('#network-form-status');button.disabled=true;
  try{
    const result=(await api('/api/network/detect',{})).result;
    status.textContent=result.problem||('本机检测结果：'+systemText(result.route)+'。');
    status.className=result.problem?'error-text':'muted';await refresh();
  }catch(e){status.textContent=e.message;status.className='error-text';}finally{button.disabled=false;}
});
$('#test-network').addEventListener('click',async()=>{if(!$('#network-form').reportValidity())return;const b=$('#test-network'),status=$('#network-form-status');b.disabled=true;b.textContent='正在提交测试…';status.className='muted';status.textContent='正在测试连接，仅访问公开接口…';try{await api('/api/network/test',networkDraft());status.textContent='测试已提交，不保存配置、不连接账户。结果显示在下方。';await refresh();}catch(e){status.textContent=e.message;status.className='error-text';}finally{b.disabled=state?.network?.diagnostic?.status==='running';if(!b.disabled)b.textContent='测试连接';}});
$('#network-form').addEventListener('submit',async e=>{e.preventDefault();const b=$('#save-network'),status=$('#network-form-status');b.disabled=true;status.textContent='正在保存本地代理配置…';status.className='muted';try{const n=(await api('/api/network',networkDraft())).result;networkDirty=false;status.textContent=n.applying?'已保存，等待在途请求结束后自动切换。':n.restartRequired?'已保存并暂停实盘，请检查启动参数后重新启动。':'配置已应用，当前为观察模式。请核对行情和账户状态后再开启实盘。';notify(status.textContent);await refresh();await loadEvents();}catch(err){status.textContent=err.message;status.className='error-text';}finally{b.disabled=false;}});
// A draft lives only in the masked controls. Never copy it to browser storage,
// the state snapshot or a timer closure. No automatic authentication or retry.
let draftTimer, draftUntil=0, draftSession=null, pendingSetup=null;
function discardDraft(){
  clearTimeout(draftTimer);draftUntil=0;draftSession=null;
  $('#credential-form').reset();$('#discard-draft').hidden=true;
}
function expireDraft(){
  if(!draftUntil||Date.now()<draftUntil)return;
  discardDraft();$('#credential-result').textContent='本页输入已超时清空，已保存凭据不受影响。';
}
$('#credential-form').addEventListener('input',()=>{
  clearTimeout(draftTimer);draftUntil=Date.now()+300000;draftSession=state?.session;
  draftTimer=setTimeout(expireDraft,300000);$('#discard-draft').hidden=false;
});
$('#discard-draft').addEventListener('click',()=>{discardDraft();$('#credential-result').textContent='本页输入已清空。';});
addEventListener('pagehide',discardDraft);
function clockFailure(sync){
  if(!sync||sync.status==='synced'||sync.resetPending||sync.status==='expired')return '';
  return (sync.samples||[]).filter(x=>['unavailable','invalid','slow','cached'].includes(x.status)).map(x=>{
    const source=x.source==='binance'?'Binance':'Polymarket';
    const reason=({timeout:'请求超时',proxy:'代理连接失败',connect:'连接失败',http:`HTTP ${x.httpStatus||'异常'}`,format:'响应格式错误',slow:'往返超过 1 秒',cached:'疑似缓存'})[x.failureCode||x.status]||'请求失败';
    return `${source} 校时${reason}`;
  }).join('；');
}
function credentialBlock(){
  if(!state||stateStale)return '等待本机控制台更新状态';
  if(state.liveEnabled)return '请先暂停实盘，再操作账户凭据';
  if(state.network?.problem)return state.network.problem;
  if(state.network?.applying)return '正在切换代理，请等待重新校时';
  if(state.network?.restartRequired)return '代理配置尚未生效，请查看上方连接提示';
  if(state.feed.status==='offline')return '离线入口不校时，请用联网入口启动';
  const sync=state.feed.timeSync;
  if(sync.status!=='synced')return clockFailure(sync)||sync.detail||'等待公开校时';
  const age=state.atUs-sync.atUs;
  if(!(age>=0&&age+(performance.now()-lastStateReceivedAt)*1000<=45000000&&sync.uncertaintyUs<=500000))return '等待新的可靠校时';
  return '';
}
function renderCredentialSetup(){
  expireDraft();
  if(draftSession&&state?.session!==draftSession)discardDraft();
  const setup=state?.accountSetup,result=$('#credential-result');
  if(pendingSetup&&state?.session!==pendingSetup.session)pendingSetup=null;
  if(pendingSetup&&setup?.taskId===pendingSetup.id&&['succeeded','failed'].includes(setup.status)){
    if(setup.status==='succeeded')discardDraft();
    result.textContent=setup.status==='failed'&&draftUntil?'本页输入暂留，可手动重试。创建结果未确认时请优先选“仅恢复已有API”。':'';
    result.className='muted';pendingSetup=null;
  }
  if(pendingSetup&&(setup?.taskId>pendingSetup.id||setup?.status==='idle'&&performance.now()-pendingSetup.at>5000)){discardDraft();pendingSetup=null;}
  const busy=credentialPosting||setup?.status==='running'||Boolean(pendingSetup);
  document.querySelectorAll('#credential-form input, #credential-form button, #clear-credentials, #sync-wallet').forEach(x=>x.disabled=busy);
  const memory=state?.accountMemory,configured=Object.values(state?.credentialStatus||{}).filter(Boolean).length;
  $('#credential-summary').textContent='查看凭据状态 · '+configured+' / 5 项已配置';
  $('#memory-panel').hidden=!memory?.available;
  if(memory?.available){
    $('#memory-heading').textContent=memory.current?'已记住此账户':memory.saved?'本机有已保存的账户':'仅本次使用';
    const verified=configured===5&&state.wallet?.atUs>0;
    $('#memory-info').textContent=state.liveEnabled?'请先暂停实盘，再管理本机加密副本。':memory.message||
      (verified?'可用系统加密保存私钥、钱包地址和 API 凭据。':'核对余额成功后可加密保存。未保存时退出即清空。');
    const save=$('#remember-account');save.hidden=memory.current;save.disabled=busy||state.liveEnabled||!verified;
    save.textContent=memory.saved?'更新加密副本':'记住此账户';
    const forget=$('#forget-account');forget.hidden=!memory.saved;forget.disabled=busy||state.liveEnabled;
  }
  const blocked=credentialBlock(),clock=$('#credential-clock');
  clock.textContent=blocked?`${blocked}。暂不能生成或恢复 API。可先填写，恢复后请手动点击；输入仅在本页暂留 5 分钟。`:'校时已通过，可提交账户认证。认证成功后请单独核对余额。';
  clock.className=blocked?'notice':'positive';
  $('#bootstrap-credentials').disabled=$('#recover-credentials').disabled=busy||Boolean(blocked);
  const recovery=state?.accountRecovery;$('#account-recovery').textContent=recovery?.sameAccountRequired?recovery.message:'';$('#account-recovery').hidden=!recovery?.sameAccountRequired;const p=$('#credential-bootstrap-status'),message=setup?.message||'';
  if(p.textContent!==message)p.textContent=message;
  p.className=setup?.status==='failed'?'error-text':setup?.status==='succeeded'?'positive':'muted';
}
async function bootstrapCredentials(mode){
  if(draftUntil&&Date.now()>=draftUntil){expireDraft();return;}
  renderCredentialSetup();
  if(credentialPosting||pendingSetup||state?.accountSetup?.status==='running'||credentialBlock())return;
  const recovering=mode==='recover';
  if(!confirm(recovering?'本次只查询并恢复已有交易API凭据，私钥留在本机。不会发送订单、授权或赎回，确认继续？':'本次将连接Polymarket官方认证接口，生成或恢复交易API凭据。私钥留在本机；不会发送订单、授权或赎回。确认继续？'))return;
  if(draftUntil&&Date.now()>=draftUntil){expireDraft();return;}
  if(credentialBlock()){renderCredentialSetup();return;}
  const form=$('#credential-form'),result=$('#credential-result');
  const values={PRIVATE_KEY:form.elements.PRIVATE_KEY.value,WALLET:form.elements.WALLET.value,mode,confirmation:'生成或恢复交易API凭据'};
  credentialPosting=true;renderCredentialSetup();result.textContent='正在提交本机账户设置任务…';result.className='muted';
  const session=state.session;
  try{
    const {result:task}=await api('/api/credentials/bootstrap',values);
    pendingSetup={id:task.taskId,session,at:performance.now()};result.textContent='任务已提交，请查看下方进度。';
    await refresh();await loadEvents();
  }
  catch(err){result.textContent=err.message;result.className='error-text';}
  finally{credentialPosting=false;renderCredentialSetup();}
}
$('#bootstrap-credentials').addEventListener('click',()=>bootstrapCredentials('create_or_recover'));
$('#recover-credentials').addEventListener('click',()=>bootstrapCredentials('recover'));
$('#credential-form').addEventListener('submit',async e=>{
  e.preventDefault();if(credentialPosting||pendingSetup||state?.accountSetup?.status==='running')return;
  if(draftUntil&&Date.now()>=draftUntil){expireDraft();return;}
  const form=e.target,values=Object.fromEntries(new FormData(form)),result=$('#credential-result');
  credentialPosting=true;renderCredentialSetup();result.textContent='正在保存本地凭据…';result.className='muted';
  try{await api('/api/credentials',values);discardDraft();result.textContent='已保存到本次进程，输入已清空。可单独执行只读余额核对。';result.className='positive';await refresh();await loadEvents();}
  catch(err){result.textContent=err.message;result.className='error-text';}
  finally{credentialPosting=false;renderCredentialSetup();}
});
async function accountMemory(operation){
  if(credentialPosting||!confirm(operation==='remember'?'仅在自己的电脑使用。确认使用当前系统用户加密保存已核对的签名私钥、交易钱包地址和 API 凭据？下次联网启动会自动恢复，仍需手动开启实盘。':'删除本机加密副本？本次进程仍保留凭据，退出后需重新填写。'))return;
  credentialPosting=true;renderCredentialSetup();
  try{const response=await api('/api/credentials/memory',{action:operation},60000);notify(response.result.message);await refresh();}
  catch(err){notify(err.message,true);}
  finally{credentialPosting=false;renderCredentialSetup();}
}
$('#remember-account').addEventListener('click',()=>accountMemory('remember'));
$('#forget-account').addEventListener('click',()=>accountMemory('forget'));
$('#clear-credentials').addEventListener('click',async()=>{if(state.accountMemory?.saved&&!confirm('只清除本次进程的凭据。下次启动仍会恢复，如需彻底清除，请另点「删除加密副本」。'))return;if(await action('/api/credentials',{clear:true},'本次进程的凭据已清除。')){discardDraft();$('#credential-result').textContent='本次凭据已清除。';}});
$('#bind-form').addEventListener('submit',async e=>{e.preventDefault();await action('/api/orders/reconcile',Object.fromEntries(new FormData(e.target)),'已核对并提交关联。');});
$('#open-live').addEventListener('click',()=>{if(!state||stateStale)return;if(!state.readiness?.canEnable){const panel=$('#inspect-checks');panel.open=true;panel.scrollIntoView({block:'start'});return;}renderLiveReview();$('#live-form').reset();$('#live-error').textContent='';$('#live-dialog').showModal();});
$('#close-live').addEventListener('click',()=>$('#live-dialog').close());
$('#live-form').addEventListener('submit',async e=>{e.preventDefault();try{if(stateStale||!state?.readiness?.canEnable)throw Error('当前状态未通过实盘检查，请核对最新阻断原因。');await api('/api/live/enable',{...Object.fromEntries(new FormData(e.target)),consent:$('#finish-consent').checked});$('#live-dialog').close();notify('真实交易已明确开启。');await refresh();await loadEvents();}catch(err){$('#live-error').textContent=err.message;}});
refresh();setInterval(refresh,2000);setInterval(()=>{if(!document.hidden&&!eventLoading&&!eventPaged&&!$('#events details[open]'))loadEvents();},15000);

async function exportDiagnostics(){
  const b=$('#export-diagnostics'),status=$('#diagnostics-status'),link=$('#diagnostics-download');if(b.disabled)return;
  b.disabled=true;link.hidden=true;$('#open-diagnostics-file').hidden=true;status.textContent='正在生成并保存公开行情脱敏诊断文件…';
  try{
    const response=await api('/api/diagnostics/export',{}),result=response.result,download=response.download;
    if(!result||result.application!=='arbitrage-live-v2'||result.schemaVersion!==1||!download||!Number.isInteger(download.byteLength)||download.byteLength<=0||!(download.expiresInSeconds>0&&download.expiresInSeconds<=3600)||!/^\/api\/diagnostics\/download\/[A-Za-z0-9_-]{43}$/.test(download.url))throw Error('报告响应不完整，未开始下载；请重新生成');
    const text=JSON.stringify(result,null,2);$('#diagnostics-text').value=text;$('#diagnostics-preview').hidden=false;
    const saved=response.localFile,local=$('#diagnostics-local');local.hidden=false;
    if(saved?.saved&&Number.isInteger(saved.byteLength)&&saved.byteLength>0&&typeof saved.path==='string'){local.textContent=`程序已直接保存并回读校验：${saved.path}（${saved.byteLength.toLocaleString('zh-CN')} 字节，UTF-8 BOM文本）。无需浏览器下载；点击“打开本机报告”。再次生成会覆盖这份报告。`;$('#open-diagnostics-file').hidden=false;}else local.textContent=saved?.error||'当前版本未返回本机文件，请复制下方报告文本。';
    link.href=download.url;link.download=download.filename;link.hidden=false;diagnosticsExpiresAt=Date.now()+download.expiresInSeconds*1000;
    status.textContent=`报告已生成（JSON ${download.byteLength.toLocaleString('zh-CN')} 字节）。${saved?.saved?'请点击“打开本机报告”，无需浏览器下载。':'可点击“浏览器下载JSON”或展开复制文本。'}包含本机代理地址，不含账户与交易数据。`;
  }catch(e){status.textContent=`报告未能下载：${e.message}。若已有报告文本，可展开复制。`;}finally{b.disabled=false;}
}
$('#export-diagnostics').addEventListener('click',exportDiagnostics);
$('#open-diagnostics-file').addEventListener('click',async()=>{const b=$('#open-diagnostics-file');b.disabled=true;try{await api('/api/diagnostics/open',{});$('#diagnostics-status').textContent='已请求在本机文本编辑器打开报告；Windows使用记事本。也可按上方路径手动打开。';}catch(e){$('#diagnostics-status').textContent=`打开报告失败：${e.message}。可按上方路径手动打开或复制报告文本。`;}finally{b.disabled=false;}});
$('#diagnostics-download').addEventListener('click',e=>{if(Date.now()>=diagnosticsExpiresAt){e.preventDefault();exportDiagnostics();}});
$('#copy-diagnostics').addEventListener('click',async()=>{const text=$('#diagnostics-text');try{await navigator.clipboard.writeText(text.value);$('#diagnostics-status').textContent='报告文本已复制，可粘贴给开发者分析。';}catch{ text.focus();text.select();$('#diagnostics-status').textContent='浏览器未允许自动复制，已选中报告，请按 Ctrl+C（Mac为⌘C）复制。';}});

setInterval(()=>{if(lastStateReceivedAt&&performance.now()-lastStateReceivedAt>5000)markStateStale();},1000);
addEventListener('visibilitychange',()=>{if(!document.hidden){if(lastStateReceivedAt&&performance.now()-lastStateReceivedAt>5000)markStateStale();refresh();}});
