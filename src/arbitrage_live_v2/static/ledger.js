'use strict';
(() => {
  const form=$('#ledger-filter'), controls=form.elements, message=$('#ledger-message');
  const size=$('#ledger-size'), pager=$('#ledger-pager'), summary=$('#ledger-summary'), list=$('#order-list');
  const day=86400000, offset=8*3600000;
  let page=1, request=0, applied=new FormData(form), dirty=true;
  const stamp=us=>new Date(us/1000+offset).toISOString().slice(0,19).replace('T',' ');
  const dateTime=us=>us?stamp(us):'未记录';
  const amount=v=>(Number(v)>0?'+':'')+money(v)+' U';
  const color=v=>Number(v)>0?'positive':Number(v)<0?'negative':'';
  function pair(primary,secondary,cls=''){
    const node=el('div');node.append(el('span',primary,cls),el('small',secondary));return node;
  }
  function row(item){
    const pos=item.position, act=el('div',undefined,'ledger-actions');
    const current=state.orders.find(o=>o.id===item.id);
    // Only the working set carries actionable reviews. Keep historical detail read-only.
    const o={...item,feeReview:current?.feeReview,feeReviewBlock:current?.feeReviewBlock,legacyReview:current?.legacyReview};
    if(current&&openStates.has(current.status)){
      act.append(button('核对',()=>action('/api/orders/reconcile',{orderId:o.id},'已提交只读核对，请展开状态查看进度。')));
      if(current.remoteId)act.append(button('撤单并核对',()=>action('/api/orders/cancel',{orderId:o.id},'已安排撤单，资金在成交核对后释放。'),'quiet danger'));
    }
    const detail=orderRecoveryCell(o,act,pos), resolved=pos?.status==='RESOLVED';
    const retries=o.attempt-1-(o.localRecheckUsed?1:0);
    const source=o.manualTest?'手动试单':retries>0?`FOK 重试 ${retries}`:o.localRecheckUsed?'未发复判':'策略订单';
    const direction=o.side==='UP'?'买涨 ↑':'买跌 ↓';
    const market=pair(direction,source,o.side==='UP'?'positive':'warning');
    market.title=`${o.market.slug} · ${o.id}`;
    const opened=pos?dateTime(o.openedUs):openStates.has(o.status)?'等待确认':'未开仓';
    const timing=pair(opened,`意图 ${dateTime(o.createdUs)}`);
    timing.title=`意图 ${stamp(o.createdUs)}${o.openedUs?'\n开仓 '+stamp(o.openedUs):''}`;
    const cost=pair(pos?`${money(pos.cost)} U`:'—',pos?`${money(pos.quantity)} 份`:Number(o.reserve)>0?`冻结 ${money(o.reserve)} U`:`预算 ${money(o.budget)} U`);
    const result=resolved?pair(`${pos.won?'胜':'负'}  ${amount(pos.pnl)}`,`结算 ${dateTime(pos.resolvedUs)}`,color(pos.pnl)):
      pos?pair('持仓中','等待官方结算','warning'):openStates.has(o.status)?pair('未决','等待核对','warning'):
      Number(o.confirmedQuantity)>0?pair('需核对','持仓记录缺失','warning'):pair('零成交','不计盈亏');
    const line=el('div',undefined,'trade-row');
    line.append(timing,market,cost,result,detail);
    if(pos)timing.className='has-position';
    if(act.children.length)line.append(act);
    return line;
  }
  function show(data){
    hideLedgerTip();
    const s=data.stats;
    page=data.page;
    const stats=[['已结算净盈亏',amount(s.pnl),`${s.resolved} 笔结算 · ${s.wins} 胜 ${s.resolved-s.wins} 负`,color(s.pnl)],
      ['订单总数',`${s.orders} 笔`,`有成交 ${s.filled} · 零成交 ${s.zero}`],
      ['成交总成本',`${money(s.cost)} U`,`含手续费 ${money(s.fee)} U`],
      ['待结算持仓',`${s.open} 笔`,`未决订单 ${s.pending} 笔`]];
    const x=data.executionStats;
    if(x){
      const n=x.filled+x.venueZero,b=x.stages;
      stats.push(['本地拦截 · 未发送',x.local+' 笔',`签前 ${b.SIGN_GATE_REJECTED} · 准备 ${b.PREPARE_REJECTED} · 发送前 ${b.SEND_GATE_REJECTED}`],
        ['有平台回报或成交',x.venue+' 笔',`待确认或证据不足 ${x.uncertain} 笔未计入`],
        ['平台零成交',x.venueZero+' 笔',`其中 FOK 未能整单成交 ${x.fokZero} 笔`],
        ['平台已知结果成交率',n?(100*x.filled/n).toFixed(1)+'%':'—',`有成交 ${x.filled} /（有成交 + 平台零成交）${n} · 按当前筛选`]);
    }
    summary.replaceChildren(...stats.map(([label,value,note,cls])=>{
      const metric=el('div');metric.append(el('span',label,'muted'),el('strong',value,cls),el('small',note,'muted'));return metric;
    }));
    if(!data.items.length)empty(list,'此范围内没有匹配的订单。');
    else{
      const head=el('div',undefined,'trade-row trade-head');
      for(const name of ['开仓 / 意图时间','方向 / 来源','成本 / 份额','盈亏 / 结算时间','订单状态与详情'])head.append(el('span',name));
      list.replaceChildren(head,...data.items.map(row));
    }
    $('#ledger-count').textContent=`共 ${s.orders} 笔 · 第 ${page} / ${data.pages} 页`;
    $('#ledger-prev').disabled=page===1;$('#ledger-next').disabled=page===data.pages;
    pager.hidden=!s.orders;
    attention(new Set(data.items.map(o=>o.id)));
  }
  function description(){
    const label=name=>Array.from(controls[name].options).find(o=>o.value===applied.get(name)).textContent;
    const t=name=>applied.get(name).replace('T',' ');
    const range=t('start')||t('end')?`${t('start')||'最早'} 至 ${t('end')||'最新'}`:'全部时间';
    return [range,label('basis'),label('source'),label('status'),'汇总包含全部匹配页'].join(' · ');
  }
  async function load(){
    dirty=true;
    if(!state||document.hidden||location.hash!=='#orders')return;
    dirty=false;
    const id=++request;
    const params=new URLSearchParams({page,size:size.value});
    for(const key of ['basis','source','status'])params.set(key,applied.get(key));
    for(const key of ['start','end'])if(applied.get(key))params.set(key+'Us',String((Date.parse(applied.get(key)+'+08:00')+(key==='end'?60000:0))*1000));
    message.textContent='正在读取本机账本…';
    try{
      const data=await api('/api/order-ledger?'+params,undefined,20000);
      if(id!==request)return;
      show(data);message.textContent=description();
    }catch(error){
      if(id!==request)return;
      message.textContent='订单查询失败，请重新查询。'+error.message;
      list.replaceChildren();summary.replaceChildren();pager.hidden=true;attention();
    }
  }
  function apply(){
    const values=new FormData(form);
    if(values.get('start')&&values.get('end')&&values.get('start')>values.get('end')){
      controls.end.setCustomValidity('结束时间不能早于开始时间');controls.end.reportValidity();return;
    }
    applied=values;page=1;load();
  }
  function reset(){form.reset();controls.end.setCustomValidity('');}
  form.addEventListener('input',()=>controls.end.setCustomValidity(''));
  form.addEventListener('submit',e=>{e.preventDefault();apply();});
  $('#ledger-reset').onclick=()=>{reset();apply();};
  $('#ledger-ranges').onclick=e=>{
    const n=Number(e.target.dataset.days);if(!Number.isFinite(n))return;
    const today=Math.floor(((state?.atUs/1000||Date.now())+offset)/day)*day;
    const date=ms=>new Date(ms).toISOString().slice(0,10);
    controls.start.value=n?date(today-(n<0?1:n-1)*day)+'T00:00':'';
    controls.end.value=n?date(today-(n<0?day:0))+'T23:59':'';
    controls.end.setCustomValidity('');apply();
  };
  size.onchange=()=>{page=1;load();};
  $('#ledger-prev').onclick=()=>{page--;load();};$('#ledger-next').onclick=()=>{page++;load();};
  function attention(visible=new Set()){
    const alerts=state.orders.filter(o=>!visible.has(o.id)&&(openStates.has(o.status)||o.feeReview||o.feeReviewBlock||o.legacyReview));
    const notice=$('#ledger-attention');notice.replaceChildren();notice.hidden=!alerts.length;
    if(alerts.length){
      notice.append(el('strong',`本页明细以外还有 ${alerts.length} 笔待处理`));
      for(const o of alerts){
        const line=el('div',undefined,'ledger-actions');
        line.append(el('span',`${time(o.createdUs)} · ${o.manualTest?'试单':'策略'} ${o.side} · 冻结 ${money(o.reserve)} U`));
        const act=el('div',undefined,'ledger-actions');
        if(openStates.has(o.status))act.append(button('核对',()=>action('/api/orders/reconcile',{orderId:o.id},'已提交只读核对。')));
        const pos=state.positions.find(p=>p.orderId===o.id);
        const detail=orderRecoveryCell({...o,openedUs:pos?.openedUs||o.comparisonEvidence?.firstConfirmedObservedUs,resolvedUs:pos?.resolvedUs},act,pos,'alert-');
        line.append(detail,act);notice.append(line);
      }
    }
  }
  window.orderLedger={changed:load};
  addEventListener('hashchange',()=>{if(dirty)load();});
  document.addEventListener('visibilitychange',()=>{if(dirty)load();});
  if(state)load();
})();
