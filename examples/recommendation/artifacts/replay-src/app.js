(() => {
  'use strict';
  let data=JSON.parse(document.getElementById('replay-data').textContent),M=data.meta,N=data.nodes,E=data.events;
  const $=id=>document.getElementById(id),NS='http://www.w3.org/2000/svg';
  let by=new Map(N.map(n=>[n.id,n])),final=Math.max(0,E.length-1);
  const reduced=matchMedia('(prefers-reduced-motion: reduce)').matches,live=!!M.live;
  const dateFmt=new Intl.DateTimeFormat('en-US',{timeZone:'Asia/Shanghai',month:'short',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false});
  const date=t=>t==null||!Number.isFinite(new Date(t).valueOf())?'Not recorded':dateFmt.format(new Date(t));
  const score=s=>s==null?'—':!M.generic&&M.metric==='accuracy'?`${Math.round(s*50)} / 50`:s!==0&&(Math.abs(s)<1e-4||Math.abs(s)>=1e7)?Number(s).toExponential(3):Number(s).toLocaleString('en-US',{maximumSignificantDigits:7});
  const gain=s=>s==null||M.baselineScore==null?'—':M.generic?`${s-M.baselineScore>=0?'+':''}${score(s-M.baselineScore)}`:M.metric==='accuracy'?`${s>=M.baselineScore?'+':''}${Math.round((s-M.baselineScore)*50)} correct`:M.baselineScore===0?'—':`${s>=M.baselineScore?'+':''}${((s/M.baselineScore-1)*100).toFixed(2)}%`;
  const epsilon=(a,b)=>M.generic?8*Number.EPSILON*Math.max(Math.abs(a),Math.abs(b),Number.MIN_VALUE):1e-12;
  const equal=(a,b)=>b!=null&&Math.abs(a-b)<=epsilon(a,b);
  const better=(a,b)=>b==null||(M.direction==='lower'?a<b-epsilon(a,b):a>b+epsilon(a,b));
  const put=(id,v)=>{$(id).textContent=v;};
  const create=(tag,attrs={},p=null)=>{const e=document.createElementNS(NS,tag);for(const[k,v]of Object.entries(attrs))e.setAttribute(k,v);if(p)p.append(e);return e;};
  let index=final,selected=M.finalBest,playing=false,timer=null,current,summary=true,cam={x:0,y:0,k:1},width=960,height=560,raf=0,pointer=null,dragged=false;
  const els=new Map(),edges=new Map(),extras=[],labels=new Map(),minis=new Map();
  let liveFollowing=live,view='',etag='',revision='',eventSignatures=E.map(e=>JSON.stringify(e));
  const milestones=[];
  const blank=()=>({seen:new Set(),scores:new Map(),historic:new Set(),peaks:new Set(),states:new Map(),details:new Map(),bestId:null,bestScore:null,strict:0,ties:0,results:0});
  let cursor=-1,state=blank();
  function reindex(){
    milestones.length=0;let best=null;const first=new Set(),batches=new Map();
    if(M.sourceKind==='experiment')for(const e of E){if(e.kind==='result'&&better(e.score,batches.get(e.time)))batches.set(e.time,e.score);}
    E.forEach((e,i)=>{const n=by.get(e.id);if(n&&!first.has(e.id)){n.birthIndex=i;first.add(e.id);}
      if(e.kind==='result'){if(batches.has(e.time)&&!equal(e.score,batches.get(e.time))){e.record='other';return;}e.record=better(e.score,best)?best==null?'baseline':'record':equal(e.score,best)?'tie':'other';if(e.record==='record')milestones.push(i);if(better(e.score,best))best=e.score;}
    });
  }
  function stateAt(target){
    if(target<cursor){state=blank();cursor=-1;}
    while(cursor<target&&cursor+1<E.length){const e=E[++cursor];state.seen.add(e.id);
      if(e.status)state.states.set(e.id,e.status);state.details.set(e.id,{...state.details.get(e.id),...e});
      if(e.kind==='result'){state.results++;state.scores.set(e.id,{score:e.score,time:e.result_time||e.time});
        if(e.record!=='other'&&better(e.score,state.bestScore)){if(state.bestScore!=null)state.strict++;state.bestScore=e.score;state.bestId=e.id;state.peaks=new Set([e.id]);state.historic.add(e.id);}
        else if(e.record!=='other'&&equal(e.score,state.bestScore)){state.ties++;state.historic.add(e.id);state.peaks.add(e.id);}
      }
    }return state;
  }
  reindex();
  const ancestry=id=>{const a=new Set();while(id&&by.has(id)&&!a.has(id)){a.add(id);id=by.get(id).parent;}return a;};
  const safeScore=n=>current.scores.get(n.id)?.score??null;
  const status={baseline:'Original baseline',complete:'Complete registered result',excluded:'Excluded by final audit',pending:'Pending / no complete result',partial:'Partial result',diagnostic:'Diagnostic record',implemented:'Implementation registered',launched:'Launched · awaiting result; liveness unknown',attempt_failed:'Failed attempt · prior scores retained'};
  function toast(t){put('toast',t);$('toast').classList.add('show');setTimeout(()=>$('toast').classList.remove('show'),2500);}
  function build(){
    for(const n of N){
      if(els.has(n.id))continue;
      if(n.parent){const p=by.get(n.parent),dx=n.x-p.x;const e=create('path',{d:`M${p.x},${p.y} C${p.x+dx*.45},${p.y} ${n.x-dx*.45},${n.y} ${n.x},${n.y}`,class:'edge','marker-end':'url(#arrow)',pathLength:1},$('edges'));const title=create('title',{},e);title.textContent=`${n.explicitParent?'Method parent':'Source relationship'}: ${n.relation}`;edges.set(n.id,e);}
      const g=create('g',{class:'node',transform:`translate(${n.x},${n.y})`,role:'button',tabindex:0,'data-id':n.id},$('nodes'));
      const ring=create('circle',{class:'selection-ring',r:16},g),face=create('circle',{class:'node-face',r:8},g),mark=create('circle',{class:'best-mark',r:3},g),hit=create('circle',{class:'hit',r:22},g);
      create('title',{},g).textContent=`${M.hideRootLabel&&n.id===M.root?'Baseline':n.label} · ${n.name}`;
      g.onclick=e=>{e.stopPropagation();if(!dragged)select(n.id);};g.onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();select(n.id,true);}};
      els.set(n.id,{g,ring,face,mark,hit});labels.set(n.id,create('text',{class:'node-label'},$('node-labels')));
      minis.set(n.id,create('circle',{cx:n.x,cy:n.y,r:13,class:'mini-node'},$('mini-nodes')));
    }
    for(const r of data.reuse){if(extras.some(x=>x.r.source===r.source&&x.r.target===r.target))continue;const a=by.get(r.source),b=by.get(r.target);if(!a||!b)continue;const p=create('path',{d:`M${a.x},${a.y} Q${(a.x+b.x)/2},${Math.min(a.y,b.y)-110} ${b.x},${b.y}`,class:'edge secondary reuse-edge','marker-end':'url(#arrow)'},$('edges'));create('title',{},p).textContent=`${r.label}: ${r.evidence}`;extras.push({r,p});}
    const b=M.bounds;$('minimap').setAttribute('viewBox',`${b[0]-120} ${b[1]-120} ${b[2]-b[0]+240} ${b[3]-b[1]+240}`);
  }
  function cameraFrame(){
    $('world').setAttribute('transform',`translate(${cam.x},${cam.y}) scale(${cam.k})`);put('zoom-readout',`${Math.round(cam.k*100)}%`);
    const v=$('mini-viewport');for(const[k,val]of Object.entries({x:-cam.x/cam.k,y:-cam.y/cam.k,width:width/cam.k,height:height/cam.k}))v.setAttribute(k,val);
    for(const n of N){if(!current.seen.has(n.id))continue;const e=els.get(n.id),r=Math.max(n.id===selected?4.8:n.id===current.bestId?4.2:current.historic.has(n.id)?3:1.6,Math.min(7.7,7.7*cam.k))/cam.k;e.face.setAttribute('r',r);e.ring.setAttribute('r',r+4/cam.k);e.hit.setAttribute('r',Math.max(r,6/cam.k));e.mark.setAttribute('r',r*.45);}
    drawLabels();
  }
  function move(target,animate=false){cancelAnimationFrame(raf);if(!animate||reduced){cam=target;cameraFrame();return;}const from={...cam},start=performance.now();function tick(now){let t=Math.min(1,(now-start)/300);t=1-(1-t)**3;cam={x:from.x+(target.x-from.x)*t,y:from.y+(target.y-from.y)*t,k:from.k+(target.k-from.k)*t};cameraFrame();if(t<1)raf=requestAnimationFrame(tick);}raf=requestAnimationFrame(tick);}
  function fit(animate=false){const ns=N.filter(n=>current.seen.has(n.id));if(!ns.length)return;const x0=Math.min(...ns.map(n=>n.x))-80,x1=Math.max(...ns.map(n=>n.x))+100,y0=Math.min(...ns.map(n=>n.y))-80,y1=Math.max(...ns.map(n=>n.y))+80;const k=Math.min(1.05,(width-90)/Math.max(620,x1-x0),(height-175)/Math.max(280,y1-y0));move({k,x:width*.51-(x0+x1)*k/2,y:(height+70)/2-(y0+y1)*k/2},animate);}
  function focus(id){const n=by.get(id),k=Math.max(cam.k,Math.min(.9,width/750));move({k,x:width*.52-n.x*k,y:height*.55-n.y*k},true);}
  function zoom(factor,x=width/2,y=height/2){$('follow').checked=false;const k=Math.max(.025,Math.min(2.4,cam.k*factor));move({k,x:x-(x-cam.x)*k/cam.k,y:y-(y-cam.y)*k/cam.k});}
  function drawLabels(){
    const boxes=[];labels.forEach(e=>e.style.display='none');
    const priority=n=>(n.id===selected?100:0)+(current.peaks.has(n.id)?90:0)+(n.id===M.root?50:0)+(current.historic.has(n.id)?10:0);
    for(const n of N.filter(n=>current.seen.has(n.id)).sort((a,b)=>priority(b)-priority(a))){
      if(n.id===M.root&&M.hideRootLabel)continue;
      const high=n.id===selected||current.peaks.has(n.id)||n.id===M.root;
      if(!high&&!current.historic.has(n.id)&&(cam.k<.28||!live&&$('highlight').getAttribute('aria-pressed')==='true'))continue;
      const t=n.label+(current.peaks.has(n.id)?M.metric==='accuracy'?' · '+score(current.bestScore):' · BEST':''),w=t.length*6+6,x=n.x*cam.k+cam.x,y=n.y*cam.k+cam.y;
      const box={x:x+10,y:y-6,w,h:13};if(box.x+w>width-12)box.x=x-w-10;
      if(box.x<8||box.x+w>width-8||box.y<60||box.y+13>height-45||(box.y<147&&box.x<340))continue;
      if(!high&&boxes.some(b=>box.x<b.x+b.w+4&&box.x+w+4>b.x&&box.y<b.y+b.h+2&&box.y+15>b.y))continue;
      boxes.push(box);const e=labels.get(n.id);e.style.display='';e.textContent=t;e.setAttribute('x',box.x);e.setAttribute('y',box.y+10);e.setAttribute('class',`node-label${current.historic.has(n.id)?' record':''}${high?' selected':''}`);
    }
  }
  function graph(previous,animate){
    const history=new Set();for(const id of current.historic)for(const a of ancestry(id))history.add(a);const active=new Set();for(const id of current.peaks)for(const a of ancestry(id))active.add(a);const dim=$('highlight').getAttribute('aria-pressed')==='true';
    for(const n of N){const e=els.get(n.id),show=current.seen.has(n.id),fresh=animate&&show&&!previous?.seen.has(n.id);e.g.style.display=show?'':'none';e.g.setAttribute('tabindex',show?0:-1);e.g.setAttribute('class',`node${current.historic.has(n.id)?' record':''}${n.status==='excluded'?' excluded':''}${!current.scores.has(n.id)?' pending':''}${selected===n.id?' selected':''}${dim&&!history.has(n.id)&&selected!==n.id?' suppressed':''}${fresh?' entering':''}`);e.g.setAttribute('aria-label',`${n.label}, ${n.name}, ${score(safeScore(n))}`);e.ring.style.display=selected===n.id?'':'none';e.mark.style.display=current.peaks.has(n.id)?'':'none';
      const edge=edges.get(n.id);if(edge){edge.style.display=show?'':'none';edge.setAttribute('class',`edge${n.explicitParent?'':' secondary'}${n.explicitParent&&history.has(n.id)?' history-path':''}${n.explicitParent&&active.has(n.id)?' current-path':''}${dim&&!history.has(n.id)?' suppressed':''}${fresh?' entering':''}`);}
      minis.get(n.id).style.display=show?'':'none';minis.get(n.id).setAttribute('class',`mini-node${current.historic.has(n.id)?' record':''}`);
    }
    for(const {r,p}of extras)p.style.display=$('reuse').checked&&current.seen.has(r.source)&&current.seen.has(r.target)?'':'none';
    cameraFrame();
  }
  function describe(e){if(!e)return{tag:'Waiting for records',title:'No recorded methods yet',verb:'Waiting'};const n=by.get(e.id);return e.kind==='result'?{tag:e.record==='record'?'New historical best':e.record==='tie'?'Tied the best observed score':'Comparable result returned',title:`${n.label} · ${score(e.score)}`,verb:e.record==='record'?'New best':e.record==='tie'?'Tied best':'Result'}:{tag:e.kind==='proposal'?(n.parent?`New method from ${by.get(n.parent)?.label||'unresolved parent'}`:n.role==='baseline'?'Baseline proposed':'Independent method proposed'):status[e.status]||'Research record updated',title:`${M.hideRootLabel&&n.id===M.root?'Baseline':n.label} · ${n.name}`,verb:({proposal:'Proposed',launch:'Launched',binding:'Implemented',analysis:'Analyzed',attempt:'Attempt returned'})[e.kind]||'Evidence recorded'};}
  function details(){
    const n=by.get(selected);if(!n){put('detail-name','Waiting for the first method');return;}const s=safeScore(n),r=current.scores.get(n.id),p=n.parent?by.get(n.parent):null;
    put('detail-id',M.hideRootLabel&&n.id===M.root?'Base':n.label);put('detail-name',n.name);put('detail-score',score(s));put('detail-gain',s==null?'Awaiting results':gain(s)+' vs baseline');
    const h=current.historic.has(n.id);put('detail-badge',current.peaks.has(n.id)?current.peaks.size>1?'Joint best':'Best observed':h?'Former best':n.status==='excluded'?'Excluded':r?'Scored':'Unscored');$('detail-badge').className='badge'+(h?'':' neutral');
    put('parent-label',!p?(n.id===M.root?'Method root':n.independent?'Independent method':'Unresolved parent'):n.explicitParent?'Method parent':'Source relationship');put('parent-link',p?`${M.hideRootLabel&&p.id===M.root?'Base':p.label} ↗`:n.id===M.root?'Baseline':n.independent?'No parent selected':'Unknown');$('parent-link').disabled=!p;$('parent-link').onclick=()=>p&&select(p.id,true);
    const detail=current.details.get(n.id)||{},state=current.states.get(n.id)||n.status;
    put('detail-proposed',date(n.proposalTime));put('detail-completed',r?date(r.time):'No result yet');put('detail-status',status[state]||state);
    put('detail-hypothesis',n.hypothesis||'No separate hypothesis text in this export.');put('detail-description',n.description||n.name);const issues=[...n.issues,...(detail.issues||[])];put('detail-issues',issues.length?(live?'Record notes: ':'Final audit: ')+issues.join('; '):'');
    put('detail-relation',`${n.parent?(n.explicitParent?'Recorded method parent: ':'Recorded source relationship: ')+(n.relation||'unknown'):n.id===M.root?'Baseline root.':n.independent?'Explicitly proposed without a method parent.':'The preserved evidence does not resolve this record\'s parent.'} ${n.birthBasis}.`);
    put('detail-source',JSON.stringify({candidate:n.id,proposalIndex:n.proposalIndex,parentEvidence:n.parentEvidence,codeVersion:detail.revision,comparison:detail.comparison,runCount:detail.runCount,action:detail.action,analysis:detail.analysis,paretoAtLatestSnapshot:M.frontier_ids?M.frontier_ids.includes(n.id):undefined,uctSelection:'Not recorded in this display source',reuse:data.reuse.filter(r=>r.target===n.id)},null,2));
  }
  function spark(){
    const p=$('sparkline');p.replaceChildren();p.dataset.index=index;p.dataset.best=current.bestScore??'';
    const rec=!M.generic&&M.metric==='mean24',x0=66,x1=495,x=i=>x0+(x1-x0)*i/Math.max(1,final);
    const observed=E.slice(0,index+1).map((e,i)=>({e,i})).filter(q=>q.e.kind==='result');
    const tick=v=>M.generic?score(Number(v.toPrecision(4))):rec?v.toFixed(3):String(Math.round(v*50));
    const label=(t,xx,yy,attrs={})=>{const el=create('text',{x:xx,y:yy,fill:'#85947b','font-size':11,...attrs},p);el.textContent=t;return el;};
    label(M.generic?`${M.metric} · ${M.direction==='lower'?'lower':'higher'} is better`:rec?'Detail · mean24':'Correct answers out of 50',x0,15,{'font-size':10});
    label(score(current.bestScore),x1,15,{'text-anchor':'end',fill:'#245b46','font-size':14,'font-weight':600});
    function panel(key,lo,hi,top,bottom,ticks,full){
      const y=s=>bottom-(bottom-top)*(s-lo)/(hi-lo),g=create('g',{'data-panel':key,'data-min':lo,'data-max':hi},p);
      if(index<final)create('rect',{x:x(index),y:top,width:x1-x(index),height:bottom-top,fill:'#f7f9f5'},g);
      for(const v of ticks){create('line',{x1:x0,x2:x1,y1:y(v),y2:y(v),stroke:'#e4e9e0','stroke-dasharray':'3 5'},g);label(tick(v),x0-10,y(v)+4,{'text-anchor':'end','font-size':10});}
      if(M.baselineScore!=null&&current.scores.has(M.root))create('line',{class:'chart-baseline',x1:x0,x2:x1,y1:y(M.baselineScore),y2:y(M.baselineScore),stroke:'#ad997b','stroke-width':1.2,'stroke-dasharray':'5 5'},g);
      const path=[];let best=null;
      for(const {e,i} of observed){if(e.record!=='other'&&better(e.score,best)){if(best!=null)path.push([x(i),y(best)]);best=e.score;path.push([x(i),y(best)]);}}
      if(path.length){path.push([x(index),y(best)]);create('path',{class:'best-observed',d:'M'+path.map(v=>v.join(',')).join(' L'),fill:'none',stroke:'#397b55','stroke-width':full&&rec?1.5:2.5,'data-best':best},g);}
      for(const {e,i} of observed){if(e.score<lo||e.score>hi)continue;const record=['baseline','record','tie'].includes(e.record),active=i===index;
        const dot=create('circle',{class:'chart-point '+(full?'result-point':'focus-point'),'data-event':i,'data-score':e.score,cx:x(i),cy:y(e.score),r:full&&rec?2.3:record?3.5:2.8,fill:record?'#f7fcf5':'#fff',stroke:active?'#245b46':record?'#568d63':'#b0b9ab','stroke-width':active?2:1.2,tabindex:0,role:'button','aria-label':`${by.get(e.id).label}, ${score(e.score)}, event ${i+1}`},g);
        create('title',{},dot).textContent=`${by.get(e.id).label} · ${score(e.score)} · Event ${i+1}`;dot.onclick=()=>go(i);dot.onkeydown=ev=>{if(ev.key==='Enter'||ev.key===' '){ev.preventDefault();go(i);}};
        if(active)create('circle',{cx:x(i),cy:y(e.score),r:7,fill:'none',stroke:'#397b55','stroke-opacity':.3,'pointer-events':'none'},g);
      }
      create('line',{class:'chart-cursor','data-event':index,x1:x(index),x2:x(index),y1:top,y2:bottom,stroke:'#6f9576','stroke-width':1,'stroke-dasharray':'3 4','pointer-events':'none'},g);
      create('line',{x1:x0,x2:x1,y1:bottom,y2:bottom,stroke:'#dfe6d9'},g);
      if(full){for(const i of [0,Math.round(final/3),Math.round(2*final/3),final])label(String(i+1),x(i),bottom+19,{'text-anchor':i===0?'start':i===final?'end':'middle','font-size':10});}
    }
    if(M.generic){const values=observed.map(q=>q.e.score);if(current.scores.has(M.root)&&M.baselineScore!=null)values.push(M.baselineScore);const lo=values.length?Math.min(...values):0,hi=values.length?Math.max(...values):1,pad=Math.max((hi-lo)*.12,Math.abs(hi)*.02,lo===0&&hi===0?1:Number.MIN_VALUE);panel('all',lo-pad,hi+pad,36,420,Array.from({length:5},(_,i)=>lo-pad+(hi-lo+2*pad)*i/4),true);}
    else if(rec){panel('detail',.12,.135,34,277,[.12,.125,.13,.135],false);label('All results · full range',x0,315);panel('all',.07,.14,335,420,[.07,.10,.14],true);}
    else panel('all',0,.6,36,420,[0,.1,.2,.3,.4,.5,.6],true);
    label('Evidence event',x0,465,{'font-size':11});label(`Event ${index+1} / ${E.length}`,x1,465,{'text-anchor':'end','font-size':11,fill:'#55784f'});
    const low=observed.filter(q=>q.e.score<.12).length;
    put('chart-note',M.generic?`${M.timeNote}. One comparable dataset/metric; no cross-metric sum. Gains are raw differences from the original baseline.`:rec?low?`${low} lower results are shown at their true values in the full-range panel.`:'Same playback event as the tree. All results are included below.':'Same playback event as the tree. Scores are absolute correct-answer counts.');
  }
  function render(prev=null,animate=false,autoFit=false){
    current=stateAt(index);if(!current.seen.has(selected))selected=E[index]?.id??null;
    put('stat-nodes',`${current.seen.size} / ${N.length}`);put('stat-results',current.results);put('stat-best',score(current.bestScore));put('stat-gain',gain(current.bestScore));put('current-date',date(E[index]?.time)+' · UTC+8');put('event-index',`Event ${E.length?index+1:0} / ${E.length}`);put('record-count',current.strict);put('tie-count',current.ties);
    $('timeline').value=index;$('timeline').disabled=!E.length;$('timeline').style.setProperty('--progress',`${index/Math.max(1,final)*100}%`);$('timeline').setAttribute('aria-valuetext',`Event ${index+1}: ${describe(E[index]).title}`);$('timeline-marks').querySelectorAll('i').forEach(e=>e.classList.toggle('reached',+e.dataset.index<=index));
    graph(prev,animate);details();spark();const d=describe(E[index]);put('event-kicker',live&&liveFollowing?'Latest recorded progress':summary?'Historical snapshot':d.tag);put('event-title',summary?`${N.length} preserved records`:d.title);$('floating-event').classList.toggle('breakthrough',E[index]?.record==='record');
    put('stage-status',playing?'Playing · '+d.verb:live&&liveFollowing?M.phase||'Following latest records':summary?'Full trajectory':'Paused · Select a node');put('inspector-state',playing?'Following events':'Node details');
    $('recent-events').replaceChildren();for(let i=Math.min(index,E.length-1);i>=Math.max(0,index-2);i--){const e=E[i],li=document.createElement('li'),b=document.createElement('button');li.className=e.record==='record'?'record':'';b.textContent=`${by.get(e.id).label} · ${describe(e).verb}`;const t=document.createElement('span');t.textContent=date(e.time);b.append(t);b.onclick=()=>go(i);li.append(b);$('recent-events').append(li);}
    controls();if(autoFit)fit(animate);
    reportHeight();
  }
  function reportHeight(){window.parent.postMessage({kind:'replay-state',key:M.key,index,height:document.querySelector('.app-shell').scrollHeight+20},'*');}
  function controls(){put('play-symbol',playing?'Ⅱ':'▶');put('play-text',playing?'Pause':index===final?'Replay':'Resume');$('play').disabled=!E.length;$('previous').disabled=index===0;$('next').disabled=index===final;$('previous-record').disabled=!milestones.some(i=>i<index);$('next-record').disabled=!milestones.some(i=>i>index);if(live)put('live-latest',liveFollowing?'Following latest':'Follow latest');}
  function stop(){playing=false;clearTimeout(timer);timer=null;controls();}
  function schedule(){if(!playing)return;if(index===final){stop();render();return;}timer=setTimeout(()=>{const prev=current;index++;selected=E[index].id;render(prev,true,$('follow').checked);schedule();},(E[index].record==='record'?1000:210)/+$('speed').value);}
  function play(){liveFollowing=false;if(playing){stop();render();return;}if(index===final){index=0;selected=E[0]?.id;}summary=false;playing=true;render(null,false,$('follow').checked);schedule();}
  function go(i){liveFollowing=false;stop();index=Math.max(0,Math.min(final,i));selected=E[index]?.id;summary=false;render(null,false,$('follow').checked);}
  function select(id,focusView=false){liveFollowing=false;stop();selected=id;summary=false;if(!current.seen.has(id)){index=by.get(id).birthIndex||0;toast('Jumped to the first evidence for this record');}render();if(focusView){$('follow').checked=false;focus(id);}}
  function timeline(){build();$('timeline').max=final;$('timeline-marks').replaceChildren();for(const i of milestones){const e=document.createElement('i');e.dataset.index=i;e.style.left=`${i/Math.max(1,final)*100}%`;$('timeline-marks').append(e);}put('date-start',date(E[0]?.time).split(',')[0]);put('date-end',date(E[final]?.time).split(',')[0]);}
  timeline();
  $('play').onclick=play;$('timeline').oninput=e=>go(+e.target.value);$('previous').onclick=()=>go(index-1);$('next').onclick=()=>go(index+1);$('previous-record').onclick=()=>go(milestones.filter(i=>i<index).at(-1));$('next-record').onclick=()=>go(milestones.find(i=>i>index));
  $('speed').onchange=()=>{if(playing){clearTimeout(timer);schedule();}};$('follow').onchange=()=>{if($('follow').checked)fit(true);};$('fit').onclick=()=>fit(true);$('zoom-in').onclick=()=>zoom(1.35);$('zoom-out').onclick=()=>zoom(1/1.35);$('locate-best').onclick=()=>current.bestId?select(current.bestId,true):toast('No result yet');
  $('highlight').onclick=()=>{const e=$('highlight');e.setAttribute('aria-pressed',e.getAttribute('aria-pressed')!=='true');graph();};$('reuse').onchange=()=>graph();
  $('go-end').onclick=()=>{liveFollowing=live;stop();index=final;selected=stateAt(final).bestId||E[final]?.id;summary=true;render(null,false,true);};
  $('about').onclick=()=>{stop();$('about-dialog').showModal();};$('close-about').onclick=()=>$('about-dialog').close();
  $('fullscreen').onclick=async()=>{try{document.fullscreenElement?await document.exitFullscreen():await $('stage').requestFullscreen();}catch{toast('Fullscreen unavailable. Use zoom to explore.');}};
  function search(){const q=$('search').value.trim().toLowerCase(),out=$('search-results');out.replaceChildren();out.hidden=!q;if(!q)return;const matches=N.filter(n=>`${n.label} ${n.name} ${n.id}`.toLowerCase().includes(q)).slice(0,10);for(const n of matches){const b=document.createElement('button');b.type='button';b.textContent=`${n.label} · ${n.name}`;b.onclick=()=>{select(n.id,true);out.hidden=true;};out.append(b);}if(!matches.length)out.textContent='No matching records';}
  $('search').oninput=search;$('search-form').onsubmit=e=>{e.preventDefault();search();$('search-results').querySelector('button')?.click();};
  $('tree').addEventListener('wheel',e=>{e.preventDefault();const r=$('tree').getBoundingClientRect();zoom(Math.exp(-e.deltaY*.0015),e.clientX-r.left,e.clientY-r.top);},{passive:false});
  $('tree').onpointerdown=e=>{if(e.button!==0)return;cancelAnimationFrame(raf);dragged=false;pointer={id:e.pointerId,x:e.clientX,y:e.clientY,cx:cam.x,cy:cam.y};};
  $('tree').onpointermove=e=>{if(!pointer||e.pointerId!==pointer.id)return;const dx=e.clientX-pointer.x,dy=e.clientY-pointer.y;if(Math.hypot(dx,dy)>4){dragged=true;$('follow').checked=false;$('tree').setPointerCapture(e.pointerId);}if(dragged){cam.x=pointer.cx+dx;cam.y=pointer.cy+dy;cameraFrame();}};
  $('tree').onpointerup=$('tree').onpointercancel=()=>{pointer=null;setTimeout(()=>dragged=false,0);};
  document.addEventListener('keydown',e=>{if(e.target.matches('input,select,button,summary')||$('about-dialog').open)return;if(e.code==='Space'){e.preventDefault();play();}if(e.key==='ArrowRight')go(index+1);if(e.key==='ArrowLeft')go(index-1);});document.addEventListener('visibilitychange',()=>{if(document.hidden)stop();});
  window.addEventListener('message',e=>{if(e.source===window.parent&&e.data?.kind==='restore-index'&&Number.isInteger(e.data.index))go(e.data.index);});
  new ResizeObserver(()=>{width=$('stage').clientWidth||960;height=$('stage').clientHeight||560;fit();}).observe($('stage'));
  current=stateAt(index);width=$('stage').clientWidth||960;height=$('stage').clientHeight||560;render(null,false,true);
  new ResizeObserver(reportHeight).observe(document.querySelector('.app-shell'));
  function update(incoming){
    const signatures=incoming.events.map(e=>JSON.stringify(e)),append=M.metric===incoming.meta.metric&&M.direction===incoming.meta.direction&&M.comparison===incoming.meta.comparison&&eventSignatures.length<=signatures.length&&eventSignatures.every((s,i)=>s===signatures[i]);
    const oldBy=by,ids=new Set(incoming.nodes.map(n=>n.id)),reset=incoming.nodes.some(n=>oldBy.has(n.id)&&['parent','x','y'].some(k=>n[k]!==oldBy.get(n.id)[k]))||N.some(n=>!ids.has(n.id));
    data=incoming;M=data.meta;N=data.nodes;E=data.events;by=new Map(N.map(n=>[n.id,n]));final=Math.max(0,E.length-1);eventSignatures=signatures;
    if(!append){state=blank();cursor=-1;}
    if(reset){for(const id of ['edges','nodes','node-labels','mini-nodes'])$(id).replaceChildren();for(const map of [els,edges,labels,minis])map.clear();extras.length=0;}
    reindex();timeline();index=liveFollowing?final:Math.min(index,final);render(null,false,liveFollowing&&$('follow').checked);
    document.querySelector('.study-toolbar h1').textContent=M.title||'Research progress';document.querySelector('.study-toolbar p').textContent=M.timeNote||'Preserved evidence';
    document.querySelectorAll('[data-metric]').forEach(e=>e.textContent=M.metric);
    document.querySelector('.page-footer').textContent=M.timeNote||'Recorded evidence';
  }
  if(live){
    $('live-controls').hidden=false;$('live-latest').onclick=()=>$('go-end').click();
    $('metric-select').onchange=()=>{view=$('metric-select').value;etag='';};
    const poll=async()=>{try{const response=await fetch('api/snapshot?view='+encodeURIComponent(view),{headers:etag?{'If-None-Match':etag}:{},cache:'no-cache'});
      if(response.status!==304){if(!response.ok)throw Error('Viewer unavailable');const payload=await response.json();etag=response.headers.get('ETag')||'';revision=payload.revision;
        const select=$('metric-select');select.replaceChildren();for(const option of payload.views){const el=document.createElement('option');el.value=option.id;el.textContent=option.label;select.append(el);}select.value=payload.selected;view=payload.selected;
        update(payload.data);put('live-warning',payload.warning||'');put('live-updated',payload.updated_at?'Data updated '+date(payload.updated_at):'Waiting for records');
      }put('live-connection','Connected · checked '+date(new Date().toISOString()));
    }catch{put('live-connection','Disconnected · last view retained');}finally{setTimeout(poll,3000);}};poll();
  }
  window.replay={go,select,play,stop,getState:()=>({index,selected,nodes:current.seen.size,results:current.results,bestScore:current.bestScore,bestId:current.bestId,playing,liveFollowing,revision}),get data(){return data;}};
})();
