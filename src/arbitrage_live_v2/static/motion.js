'use strict';
(() => {
  const study=$('#motion-study'), count=$('#motion-count'), groups=$('#motion-groups'), recent=$('#motion-recent');
  const signed=v=>v==null?'缺测':(v>0?'+':'')+money(v);
  const ratio=(n,d)=>d?`${n}/${d} · ${(100*n/d).toFixed(1)}%`:'—';
  let active, request=0, stamp;

  function current(m){
    const box=$('#motion-now');
    if(!m){
      box.replaceChildren(el('p',active?'等待有效方向与同步行情，历史机会见累计统计。':'激活策略后开始采样。','muted'));
      return;
    }
    box.replaceChildren(el('strong',`${m.side==='UP'?'买涨 UP':'买跌 DOWN'} · ${m.group}`),
      el('span',` · ${time(m.atUs)}`,'muted'),
      el('p',`卖一 ${money(m.bestAsk)} · 限价 ${money(m.cap)} 内 ${money(m.depth)} 份`,'muted'));
    const wrap=el('div',undefined,'table-wrap');
    table(wrap,['窗口','BTC 涨跌','方向','卖一变化','深度变化'],Object.entries(m.windows).map(([s,v])=>{
      const b=v.signedBps;
      const label=b==null?'缺测':Math.abs(b)<.5?'横盘':b>0?'有利':'不利';
      return [s+' 秒',signed(v.btcDelta),el('span',label,label==='有利'?'motion-good':label==='不利'?'motion-bad':'muted'),signed(v.askDelta),signed(v.depthDelta)];
    }),'等待采样');
    box.append(wrap);
  }

  async function load(){
    const id=++request;
    groups.replaceChildren();recent.replaceChildren();
    count.textContent=active?'正在读取本机记录…':'请先激活策略实例。';
    if(!active)return;
    try{
      const data=await api('/api/entry-motion?instance='+encodeURIComponent(active));
      if(id!==request||data.instance!==active)return;
      count.textContent=`当前实例累计 ${data.count} 次机会 · ${time(state.atUs)} 读取`;
      if(!data.count){empty(groups,'还没有新机会，旧版订单不会补算动能。');return;}
      table(groups,['3 秒分组','观察','实盘','实盘成交率','结算方向胜率','扣费损益 U','组内最长连负'],
        data.groups.map(g=>[g.group,g.observe,g.live,ratio(g.fills,g.live),ratio(g.wins,g.settled),money(g.pnl),g.settled?g.maxLossStreak:'—']));
      table(recent,['首次入场','模式','方向','动能','1 秒 BTC','3 秒 BTC','5 秒 BTC','10 秒 BTC','卖一','限价内份额','结果','损益 U'],
        data.recent.map(m=>[time(m.atUs),m.mode==='live'?'实盘':'观察',m.side,m.group,
          ...[1,3,5,10].map(s=>signed(m.windows[s]?.btcDelta)),money(m.bestAsk),money(m.depth),m.status,money(m.pnl)]));
    }catch(error){if(id===request)count.textContent='统计读取失败：'+error.message;}
  }
  window.renderMotion=s=>{
    const changed=active!==s.active;
    if(changed){active=s.active;request++;if(study.open)load();}
    const next=s.entryMotion?.atUs??null;
    if(changed||next!==stamp){stamp=next;current(s.entryMotion);}
  };
  study.addEventListener('toggle',()=>{if(study.open)load();});
  $('#motion-reload').addEventListener('click',load);
  $('#motion-link').addEventListener('click',()=>{
    if(study.open)load();else study.open=true;
    requestAnimationFrame(()=>study.scrollIntoView({block:'start'}));
  });
  if(state)window.renderMotion(state);
})();
