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
    url=null;download.removeAttribute('href');text.value='';output.hidden=true;results.hidden=true;
    $('#history-slots').replaceChildren();status.textContent='';status.className='muted';
  }
  function range(hours){
    const until=Math.ceil((state?.atUs/1000||Date.now())/60000)*60000;
    start.value=localInput(until-hours*3600000);end.value=localInput(until);
  }
  function line(e){
    const box=el('div',undefined,'history-line');
    const title=[e.time.slice(11)+(e.through?' – '+e.through.slice(11):''),e.mode&&modeName(e.mode),e.side,
      e.level&&`第 ${e.level} 档`,e.budget&&`${e.budget} U${e.amountMode==='principal'?' 本金':e.amountMode==='total'?' 含费':''}`,
      e.message,e.records&&`合并 ${e.records} 条`];
    box.append(el('div',title.filter(Boolean).join(' · ')));
    const facts=Object.entries(e.metrics||{}).map(([k,v])=>`${k} ${v}`);
    if(e.unmet)facts.push('未通过 '+e.unmet.join('、'));
    if(e.waiting)facts.push('等待 '+e.waiting.join('、'));
    if(e.durationUs!=null)facts.push(`间隔 ${(e.durationUs/1e6).toFixed(1)} 秒`);
    if(e.firstUnavailable){
      for(const [side,book] of Object.entries(e.firstUnavailable.books))facts.push(side+(book.fresh?' 盘口新鲜':' 盘口缺失或过期'));
    }
    if(facts.length)box.append(el('div',facts.join(' · '),'muted'));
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
    $('#history-context').textContent=previous?`时段前最后一条启停记录 · ${previous.time} · ${previous.message}`:'时段前未找到启停记录。';
    $('#history-count').textContent=`${report.count} 条记录 · ${report.slots.length} 个时段`;
    for(const s of report.slots){
      const row=el('details',undefined,'history-slot'), head=el('summary');
      const span=`${s.start.slice(5,16)} – ${s.end.slice(11,16)}`;
      head.append(el('strong',span),el('span',s.modes.map(modeName).join(' / ')||'—','muted'),
        el('span',`${s.count} 条 · 入场 ${s.checks} 条`,'muted'),el('span',s.highlight,s.count?'':'muted'));
      row.append(head);
      row.addEventListener('toggle',()=>{
        if(!row.open||row.childElementCount>1)return;
        if(!s.count)row.append(el('p','所选类别在该时段没有记录，无法推断当时运行状态。','muted'));
        for(const e of s.events)row.append(line(e));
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
      status.textContent=`${report.start} 至 ${report.endExclusive}（北京时间） · ${report.count?'查询完成':'没有匹配记录，请核对日期和筛选类别'}`;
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
  $('#history-open').addEventListener('click',async()=>{
    try{await api('/api/audit/open',{});}catch(error){status.textContent=error.message;}
  });
  $('#history-copy').addEventListener('click',async()=>{
    try{await navigator.clipboard.writeText(text.value);status.textContent='已复制时段脱敏报告。';}
    catch{$('#history-preview').open=true;text.focus();text.select();status.textContent='已选中报告，请按 Ctrl+C 复制。';}
  });
  range(1);
})();
