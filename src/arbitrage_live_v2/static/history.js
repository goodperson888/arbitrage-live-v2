'use strict';
(() => {
  const form=$('#history-form'), controls=$('#history-controls'), status=$('#history-status');
  const start=$('#history-start'), end=$('#history-end'), output=$('#history-output');
  const text=$('#history-text'), results=$('#history-results'), download=$('#history-download');
  const localInput=ms=>new Date(ms+8*3600000).toISOString().slice(0,16);
  const modeName=mode=>mode==='live'?'实盘':'观察';
  let url;
  function clear(){
    if(url)URL.revokeObjectURL(url);
    $('#comparison-output').hidden=true;$('#comparison-download').removeAttribute('href');
    url=null;download.removeAttribute('href');text.value='';output.hidden=true;results.hidden=true;
    $('#history-slots').replaceChildren();status.textContent='';status.className='muted';
  }
  function range(hours){
    const until=Math.ceil((state?.atUs/1000||Date.now())/60000)*60000;
    start.value=localInput(until-hours*3600000);end.value=localInput(until);
  }
  const ms=v=>v==null?'未知':`${+(v/1000).toFixed(2)} ms`;
  const rate=(v,total)=>total?`${(100*v/total).toFixed(1)}%`:'—';
  const failures={timeout:'超时',proxy:'代理异常',connect:'连接失败',format:'格式异常',validation:'校验失败',protocol:'协议异常',http:'HTTP 错误'};
  const failure=v=>[failures[v.failureCode]||v.failureCode,v.httpStatus].filter(Boolean).join(' ');
  function timing(box,c,showReason=true){
    const add=parts=>box.append(el('div',parts.filter(Boolean).join(' · '),'muted'));
    add([showReason&&(c.message||(c.status==='synced'?'当时校时已同步':'校时原因未记录')),c.ageUs!=null&&`距当时采样 ${ms(c.ageUs)}`,
      c.estimatedOffsetUs!=null&&`估计偏差 ${ms(c.estimatedOffsetUs)}`,c.anchorDeltaUs!=null&&`调整 ${ms(c.anchorDeltaUs)}`,
      c.uncertaintyUs!=null&&`保护判定值 ${ms(c.uncertaintyUs)}`,c.limitUs!=null&&`上限 ${ms(c.limitUs)}`,
      c.measurementUncertaintyUs!=null&&`测量不确定度 ${ms(c.measurementUncertaintyUs)}`]);
    for(const s of c.samples||[])add([s.source==='clob'?'Polymarket':'Binance',
      ({ok:'正常',unavailable:'不可用',slow:'响应慢',cached:'缓存响应',skewed:'有偏差',invalid:'返回无效',clock_changed:'时钟跳变'})[s.status]||s.status||'状态未知',
      `耗时 ${ms(s.rttUs)}`,s.offsetUs!=null&&`偏差 ${ms(s.offsetUs)}`,failure(s)]);
  }
  function network(box,e){
    if(e.dataBlocks)box.append(el('strong','当时受阻 · '+e.dataBlocks.join('、'),'history-block'));
    if(e.clock)timing(box,e.clock,false);
    const n=e.network;
    if(!n){
      if(e.type==='ENTRY_CHECK'&&e.side)box.append(el('div','缺少可匹配的同一时刻快照，无法区分推送延迟与静止盘口。','muted'));
      return;
    }
    const details=el('details'),ws=n.ws;
    details.open=!!e.dataBlocks;
    details.append(el('summary',n.fromCache?'同一时刻的旧版缓存快照 · 未保存的字段显示未知':'判断当时的盘口与校时'));
    const add=parts=>details.append(el('div',parts.filter(Boolean).join(' · '),'muted'));
    const stateName={connected:'已连接',connecting:'连接中',reconnecting:'重连中',blocked:'受阻',idle:'空闲',pending:'等待',ready:'就绪'};
    add(['WebSocket '+(stateName[ws.status]||'状态未知'),failure(ws),`距消息 ${ms(ws.lastMessageAgeUs)}`,`距心跳 ${ms(ws.lastPongAgeUs)}`,'心跳不刷新卖盘']);
    for(const [side,b] of Object.entries(n.books)){
      const source={market_stream:'推送',clob_rest_snapshot:'REST 完整核验'}[b.freshnessSource];
      add([side,source||'来源未知',b.fresh==null?'':b.fresh?'有效':'缺失或过期',`来源年龄 ${ms(b.sourceAgeUs)}`,`接收年龄 ${ms(b.receivedAgeUs)}`,
        b.thresholdUs!=null&&`上限 ${ms(b.thresholdUs)}`,b.rawSourceAgeUs!=null&&`原始版本年龄 ${ms(b.rawSourceAgeUs)}`]);
      const r=b.rest;
      add([`${side} WS 卖盘`,b.stream?`来源年龄 ${ms(b.stream.sourceAgeUs)}，接收年龄 ${ms(b.stream.receivedAgeUs)}`:'未记录',
        'REST '+({confirmed:'核验通过',superseded:'未采纳',blocked:'核验失败'}[r?.status]||'未记录'),
        r&&`距核验 ${ms(r.atAgeUs)}`,r&&`耗时 ${ms(r.rttUs)}`,r?.message,r&&failure(r),r?.lastConfirmedAgeUs!=null&&`距上次通过 ${ms(r.lastConfirmedAgeUs)}`]);
    }
    timing(details,n.clock);box.append(details);
  }
  function line(e){
    const box=el('div',undefined,'history-line');
    const title=[e.time.slice(11)+(e.through?' – '+e.through.slice(11):''),e.mode&&modeName(e.mode),e.side,
      e.level&&`第 ${e.level} 档`,e.budget&&`${e.budget} U${e.amountMode==='principal'?' 本金':e.amountMode==='total'?' 含费':''}`,
      e.message,e.records&&`合并 ${e.records} 条`];
    box.append(el('div',title.filter(Boolean).join(' · ')));
    const facts=Object.entries(e.metrics||{}).map(([k,v])=>`${k} ${v}`);
    if(e.decisionTrace){
      const x=e.decisionTrace,b=x.book;
      const stage={signal:'策略信号',probe:'理论机会检查',resize:'档位扩额',intent:'已生成意图',preflight:'订单预检',observe:'观察意图',risk:'风控',retry:'有限重试',hold:'暂缓'};
      const status={missing:'缺失',stale:'已过期',empty:'无卖单',below_min:'低于策略下限',above_cap:'超过策略限价',in_range:'卖一在策略范围'};
      if(stage[x.stage])facts.push(`判断阶段：${stage[x.stage]}`);
      if(x.spot)facts.push(`Spot ${x.spot} / 开盘 ${x.anchor??'—'}`);
      if(x.barEndUs)facts.push(`指标收盘 ${time(x.barEndUs)}`);
      if(x.volumeMinutes!==undefined)facts.push(`T121 量价分钟线 ${x.volumeMinutes}/105`);
      if(x.volumeBTC!==undefined)facts.push(`上根五分钟成交量 ${x.volumeBTC} BTC`);
      if(x.probeQuotePassed===false)facts.push('本次 1U 理论报价深度不足，未进入档位扩额');
      if(x.probeAtUs)facts.push(`首次 1U 探测 ${time(x.probeAtUs)}${x.probeAllowed===false?'（EMA 拒绝）':''}`);
      if(b){
        const source={market_stream:'WS 推送',clob_rest_snapshot:'REST 核验'}[b.freshnessSource];
        facts.push(`${x.side} ${source||'盘口'} · ${status[b.state]||'证据不足'}`);
        if(b.bestAsk)facts.push(`卖一 ${b.bestAsk} × ${b.bestAskShares} 份`);
        if(b.cap)facts.push(`限价 ${b.cap} 内 ${b.levels} 档共 ${b.availableShares} 份（可见量，不保证成交）`);
        if(b.rawSourceUs)facts.push(`原始版本年龄 ${ms(x.atUs-b.rawSourceUs)}`);
        if(b.verifiedUs)facts.push(`完整核验距判断 ${ms(x.atUs-b.verifiedUs)}`);
      }
    }
    if(e.previewDepth){
      const d=e.previewDepth;
      facts.push(`${d.capMode==='custom'?'自定义':'策略'}限价 ${d.cap??'—'}`,`卖一 ${d.bestAsk??'—'}`);
      if(d.availableShares!=null)facts.push(`限价内 ${d.eligibleLevels} 档共 ${d.availableShares} 份`);
      if(d.requiredShares!=null)facts.push(`需至少 ${d.requiredShares} 份`);
      if(d.requiredBudget!=null)facts.push(`可承接 ${d.availableBudget} U，需 ${d.requiredBudget} U`);
      if(d.tickSize)facts.push(`价格步长 ${d.tickSize}`);
      if(d.minimumWarning)facts.push('最低份额仅警告');
      if(d.message&&!e.message.includes(d.message))facts.push(d.message);
    }
    facts.push(...reviewFacts(e));
    if(e.orderType)facts.push('订单类型 '+e.orderType);
    if(e.rejectStage)facts.push(e.rejectStage==='ORDER_ACK'?'收到拒绝回执':'本地拦截 · 未发送');
    if(e.entryMotion){
      const m=e.entryMotion;
      facts.push('首次入场 '+m.side+' · '+m.group,...Object.entries(m.windows).map(([s,v])=>s+'秒 BTC '+(v.btcDelta??'缺测')));
    }
    if(e.sendDepth){
      const d=e.sendDepth;
      facts.push(`发送前本地快照 · 限价 ${d.cap??'未知'}`);
      if(d.availableShares!=null)facts.push(`限价内共 ${d.availableShares} 份 · 本单 ${d.quantity??'未知'} 份`);
      else if(d.availableBudget!=null)facts.push(`限价内可承接 ${d.availableBudget} U · 本单预算 ${d.budget??'未知'} U`);
    }
    if(e.httpStatus&&e.code!=='fee_review_failed'&&e.type!=='RUNTIME_ERROR')facts.push(`HTTP ${e.httpStatus}`);
    if(e.excess)facts.push(`超过原预算 ${e.excess} U`);
    if(e.newBudget)facts.push(`复核含费预算 ${e.newBudget} U`);
    if(e.recognitionToSendUs!=null)facts.push(`识别至发送 ${ms(e.recognitionToSendUs)}`);
    for(const [key,label] of Object.entries({recognitionToQueueUs:'识别至入队',queueUs:'排队',recognitionToBlockUs:'识别至本地拦截',signLoadUs:'签前等锁及读取',finalLoadUs:'发送前等锁及读取',metadataRefreshUs:'参数重查',signReviewUs:'签前核验',prepareUs:'签名准备',finalReviewUs:'发送前核验'})){
      if(e[key]!=null)facts.push(`${label} ${ms(e[key])}`);
    }
    if(e.httpResponseUs!=null)facts.push(`请求往返 ${ms(e.httpResponseUs)}`);
    if(e.rejectionDepth){
      const d=e.rejectionDepth;
      if(d.sendAgeUs!=null)facts.push(`发送前盘口源年龄 ${ms(d.sendAgeUs)}`);
      facts.push(rejectionSummary(d));
    }
    if(e.candles?.firstMissingEndUs){
      const c=e.candles;
      facts.push(`首根缺失收盘 ${time(c.firstMissingEndUs)} · 共缺 ${c.missing} 根 · ${c.status==='reseeded'?'加载':'补齐'} ${c.filled} 根 · 第 ${c.attempts} 次 · ${c.durationMs} ms`);
    }
    if(e.accountRead)facts.push(accountFacts(e.accountRead));
    if(e.unmet)facts.push('未通过 '+e.unmet.join('、'));
    if(e.waiting)facts.push('等待 '+e.waiting.join('、'));
    if(e.recovery?.source)facts.push(e.recovery.source==='automatic'?'自动重连':'手动重连');
    if(e.durationUs!=null)facts.push(`持续 ${+(e.durationUs/1e6).toFixed(3)} 秒`);
    if(e.firstUnavailable){
      for(const [side,book] of Object.entries(e.firstUnavailable.books))facts.push(side+(book.fresh?' 盘口新鲜':' 盘口缺失或过期'));
    }
    if(facts.length)box.append(el('div',facts.join(' · '),'muted'));
    if(e.receipt)box.append(receiptDetails(e.receipt));
    network(box,e);
    for(const c of e.preflight||[]){
      const reason={minimum:'最低份额拦截',depth:'深度不足',precision:'精度不符',fee:'费率不可用',book:'盘口不可用'};
      const detail=[`${c.side} 候选预检`,c.allowed?'通过':reason[c.code]||'未通过',c.minimumWarning&&'最低份额仅警告',
        c.principal&&`本金 ${c.principal} U`,c.shares&&`${c.shares} 份`,c.minShares&&`最低 ${c.minShares} 份`,c.feeReserve&&`预留费用 ${c.feeReserve} U`];
      box.append(el('div',detail.filter(Boolean).join(' · '),'muted'));
    }
    return box;
  }
  function render(report){
    const list=$('#history-slots'),previous=report.previousControl;
    const jumps=new Map(),signals=$('#history-signals'),groups=report.blockedSignals;
    signals.replaceChildren(el('h3',`实盘方向信号受阻${groups?' · '+groups.length+' 组':''}`),
      el('p',groups?report.signalScope:'选择「全部排查事件」可核对方向信号及后续执行。','muted'));
    if(groups?.length===0)signals.append(el('p','未找到符合条件的记录。证据不足时无法排除中断。','muted'));
    for(const g of groups||[]){
      const later=g.laterSubmission?'随后进入发送阶段':g.laterAttempt?'随后有入场意图':'该时段内未见后续意图';
      const btn=el('button',`${g.time.slice(5)} · ${g.side} · ${g.reasons.join('、')} · ${later} ›`,'button quiet');
      btn.type='button';btn.addEventListener('click',()=>jumps.get(g.slot)(g.eventIndex));signals.append(btn);
    }
    table($('#history-hour-table'),['北京时间','采样 / 区间秒','双侧盘口有效','校时有效','实盘开启秒','执行条件通过'],
      report.hourly.map(h=>[h.hour.slice(5),`${h.sampled} / ${h.seconds}`,rate(h.books,h.sampled),rate(h.clock,h.sampled),
        h.sampled?h.enabled:'—',rate(h.ready,h.enabled)]),'无采样');
    $('#history-context').textContent=previous?`时段前最后一条启停记录 · ${previous.time} · ${previous.message}`:'时段前未找到启停记录。';
    const errors=report.slots.flatMap(s=>s.events).filter(e=>e.type==='RUNTIME_ERROR');
    const occurrences=errors.reduce((n,e)=>n+e.records,0);
    $('#history-count').textContent=`${report.count} 条记录 · ${report.slots.length} 个时段`+(errors.length?` · 运行异常 ${occurrences} 次`:'');
    for(const s of report.slots){
      const row=el('details',undefined,'history-slot'), head=el('summary');
      const span=`${s.start.slice(5,16)} – ${s.end.slice(11,16)}`;
      head.append(el('strong',span),el('span',s.modes.map(modeName).join(' / ')||'—','muted'),
        el('span',`${s.count} 条 · 入场 ${s.checks} 条`,'muted'),el('span',s.highlight,s.count?'':'muted'));
      row.append(head);
      function populate(){
        if(!row.open||row.childElementCount>1)return;
        if(!s.count)row.append(el('p','所选类别在该时段没有记录，无法推断当时运行状态。','muted'));
        for(const e of s.events)row.append(line(e));
      }
      row.addEventListener('toggle',populate);
      jumps.set(s.start,index=>{
        row.open=true;populate();const target=row.children[index+1];
        target.tabIndex=-1;target.focus({preventScroll:true});target.scrollIntoView({block:'center'});
      });
      list.append(row);
    }
    results.hidden=false;
  }
  async function run(save){
    if(controls.disabled||!form.reportValidity())return;
    clear();controls.disabled=true;
    try{
      const request={startUs:Date.parse(start.value+'+08:00')*1000,endUs:Date.parse(end.value+'+08:00')*1000,view:$('#history-view').value};
      status.textContent=save?'正在生成历史报告…':'正在读取历史记录…';
      const data=await api(save?'/api/audit/export':'/api/audit/query',request,30000);
      const report=save?data.result:data;
      render(report);
      status.textContent=`${report.start} 至 ${report.endExclusive}（北京时间） · ${report.count?'查询完成':report.hourly.some(h=>h.sampled)?'无匹配事件，可查看每小时统计':'没有匹配记录，请核对日期和筛选类别'}`;
      if(!save)return;
      const file=data.localFile;
      text.value=JSON.stringify(report,null,2);$('#history-preview').open=false;
      url=URL.createObjectURL(new Blob([text.value],{type:'application/json'}));download.href=url;
      $('#history-path').textContent=file.saved?`已保存并回读校验 ${file.byteLength.toLocaleString()} 字节 · ${file.path}`:file.error;
      $('#history-open').hidden=!file.saved;output.hidden=false;
    }catch(error){status.textContent=error.message;status.className='error-text';}
    finally{controls.disabled=false;}
  }
  form.addEventListener('input',clear);
  form.addEventListener('submit',e=>{e.preventDefault();run(false);});
  for(const button of form.querySelectorAll('[data-range]'))button.addEventListener('click',()=>{range(+button.dataset.range);run(false);});
  $('#history-export').addEventListener('click',()=>run(true));
  $('#comparison-export').addEventListener('click',async()=>{
    if(controls.disabled||!form.reportValidity())return;
    clear();controls.disabled=true;
    try{
      status.textContent='正在按原策略实例整理对照包…';
      const request={startUs:Date.parse(start.value+'+08:00')*1000,endUs:Date.parse(end.value+'+08:00')*1000};
      const {content,localFile:file}=await api('/api/comparison/export',request,30000);
      const r=JSON.parse(content);
      const instances=Object.values(r.instances), strategies=new Set(instances.map(i=>i.strategyId+' · '+(i.sizing==='martin11'?'11 档':'固定金额')));
      const tag=r.deviceId.slice(0,8), link=$('#comparison-download');
      const stamp=us=>localInput(us/1000).replace(/[-:]/g,'');
      const blob=new Blob([content],{type:'application/json'});
      if(!blob.size||blob.size>16777216||(file.saved&&file.byteLength!==blob.size))throw Error('下载内容大小异常，请检查本机文件或缩短时段。');
      url=URL.createObjectURL(blob);link.href=url;
      link.download='V2-'+tag+'-'+stamp(r.startUs)+'-'+stamp(r.endUs)+'.comparison.json';
      const orders=Object.values(r.orders), windows=orders.map(o=>o.comparisonContext?.follow).filter(f=>f?.roundIndex);
      const prior=windows.filter(f=>f.previousOutcome).length;
      status.textContent='对照包已生成 · 来源 '+tag+' · '+instances.length+' 个实例 · '+orders.length+' 笔策略订单 · '+[...strategies].join('、')+'。'
        +(windows.length?'其中 '+windows.length+' 笔有跟随场次，'+prior+' 笔含上一场记录。':'')+'只需发送 .comparison.json 文件。';
      $('#comparison-path').textContent=file.saved?'本机副本已校验（下次覆盖） · '+file.byteLength.toLocaleString()+' 字节 · '+file.path:file.error;
      $('#comparison-output').hidden=false;link.click();
    }catch(error){status.textContent=error.message;status.className='error-text';}
    finally{controls.disabled=false;}
  });
  $('#history-open').addEventListener('click',async()=>{
    try{await api('/api/audit/open',{});}catch(error){status.textContent=error.message;}
  });
  $('#history-copy').addEventListener('click',async()=>{
    try{await navigator.clipboard.writeText(text.value);status.textContent='已复制时段脱敏报告。';}
    catch{$('#history-preview').open=true;text.focus();text.select();status.textContent='已选中报告，请按 Ctrl+C 复制。';}
  });
  range(1);
})();
