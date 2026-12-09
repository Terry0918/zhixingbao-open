(async function(){
  const caseId=new URLSearchParams(location.search).get('case_id');
  const plan=new URLSearchParams(location.search).get('plan')||'basic';
  if(!caseId)return;
  const esc=s=>String(s??'—').replace(/[&<>"']/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
  try{
    const response=await fetch('/api/report/case/'+encodeURIComponent(caseId));
    const data=await response.json();
    if(!response.ok||!data.scorecard)return;
    const score=data.scorecard;
    const dimensions=(plan==='pro'?score.dimensions:score.dimensions.slice(0,3));
    const card=document.createElement('div');
    card.className='card';
    card.innerHTML=`<style>.scoretop{display:flex;gap:24px;align-items:center}.scorebig{font-size:52px;font-weight:900;color:#0d5b96}.stars{font-size:25px;color:#ef9b19}.dimension{margin:13px 0}.bar{height:9px;background:#e5edf3;border-radius:9px;overflow:hidden}.bar i{display:block;height:100%;background:linear-gradient(90deg,#168f74,#f0a128)}@media(max-width:600px){.scoretop{display:block}}</style>
      <h2>执行价值综合评分</h2><div class="scoretop"><div><span class="scorebig">${score.total}</span>/100</div><div><div class="stars">${'★'.repeat(score.stars)}${'☆'.repeat(5-score.stars)}</div><b>${esc(score.grade)}</b><p class="muted">规则评分用于比较推进优先级，不代表回款概率。</p></div></div>
      ${dimensions.map(x=>`<div class="dimension"><b>${esc(x.name)}：${x.score}/${x.max}</b><div class="bar"><i style="width:${Math.round(x.score/x.max*100)}%"></i></div><small>${esc(x.comment)}</small></div>`).join('')}
      ${plan==='basic'?'<p><b>补 40 元升级 49 元完整报告：</b>解锁变现回款、证据追责两项评分及完整评分解释。</p>':''}`;
    const first=document.querySelector('#app .card');
    if(first)first.insertAdjacentElement('afterend',card);
    if(plan==='pro'){
      const analysis=document.createElement('div');analysis.className='card';
      analysis.innerHTML='<h2>案件现状专业分析</h2>'+data.case_analysis.map((x,i)=>`<h3>${['现阶段定位','有利因素','主要障碍','建议策略'][i]}</h3><p>${esc(x)}</p>`).join('')+
        `<h3>法条与类案检索框架</h3><ul><li>《刑法》第313条及法释〔2024〕13号：重点核验“有能力执行”与“拒不执行”的具体行为。</li><li>《最高人民法院关于人民法院强制执行股权若干问题的规定》：股权可冻结、评估、拍卖，但须核验价值及权利负担。</li><li>查封冻结规范：重点核对首封、轮候、期限、续封及优先受偿顺位。</li><li>类案关键词：终本后发现股权、虚假转让、低价处分、违反财产报告令、拒执自诉。</li></ul><p class="muted">正式提交时应由律师按案件所在地、裁判年份和最新有效法源复核。</p>`;
      card.insertAdjacentElement('afterend',analysis);
    }
  }catch(e){/* 主报告可继续使用，评分加载失败不阻断 */}
})();
