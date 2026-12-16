(function(){
var D=JSON.parse(document.getElementById('report-data').textContent),dec={},marks={},draft=null,mode=false,hit=null,drag=null,saveHandle=null;
Object.keys(D.decisionsFile).forEach(function(k){dec[k]=D.decisionsFile[k]});
Object.keys(D.marksFile).forEach(function(k){marks[k]=D.marksFile[k]});
function $(id){return document.getElementById(id)}
function el(tag,cls,text){var e=document.createElement(tag);if(cls)e.className=cls;if(text!==undefined)e.textContent=text;return e}
function who(){return $('reviewer').value.trim()}
function stamp(o){var w=who();if(w)o.reviewer=w;o.decidedAt=new Date().toISOString();return o}
function exportEntries(kind,local){
  var shared=D.trackEntries[kind],inherited=D.inherited[kind];
  // Keep a default unscoped only when it still wins on every frame.
  function globalEntry(id){return local[id]&&local[id].frame==null&&inherited[id].length===D.frameCount-1}
  var entries=Object.values(local).map(function(e){
    return e.frame!=null||globalEntry(e.id)?e:Object.assign({},e,{frame:D.frame})
  }).concat(D.foreign[kind]);
  Object.keys(shared).forEach(function(id){
    if(globalEntry(id))return;
    inherited[id].forEach(function(frame){
      entries.push(Object.assign({},shared[id],{frame:frame}))
    })
  });
  return entries}
function exportObj(){
  var ds=exportEntries('decisions',dec),ms=exportEntries('marks',marks);
  var revisions=Object.assign({},D.reviewRevisions||{});revisions[D.frame]=D.reviewRevision||1;
  var reviewed=(D.reviewedFrames||[]).filter(function(f){return f!==D.frame}).concat([D.frame]);
  return {schema:1,decisions:ds,marks:ms,reviewedFrames:reviewed,reviewRevisions:revisions}}
window.__forge_uiExport=exportObj;
function refresh(){var o=exportObj();$('export-json').value=JSON.stringify(o,null,2)+'\n';
  $('export-count').textContent='решений: '+Object.keys(dec).length+' · меток: '+Object.keys(marks).length}
function syncDecision(card){
  var id=card.dataset.id,d=dec[id],summary=card.querySelector('.decision-note');
  if(!d&&!summary)return; // Keep noise from the comparison itself.
  var tag=card.querySelector('.decision-tag'),reopened=D.reopened.includes(id);
  if(tag)tag.remove();
  if(!d){summary.remove();return}
  var label=d.verdict==='false_positive'?'шум':d.verdict==='skip'?'отклонён человеком':'';
  if(label&&!reopened)(card.querySelector('.head')||card).appendChild(el('span','tag decision-tag',label));
  if(!summary){summary=el('div','note decision-note');card.insertBefore(summary,card.querySelector('.decide'))}
  summary.textContent='решение человека: '+d.verdict+(d.reviewer?' ('+d.reviewer+')':'')+(d.note?': '+d.note:'')+
    (reopened?' — переоткрыт: значения уехали из-под решения':'')}
function sync(card){var id=card.dataset.id,d=dec[id];
  syncDecision(card);
  card.querySelectorAll('[data-verdict]').forEach(function(b){b.classList.toggle('on',!!d&&d.verdict===b.dataset.verdict)});
  card.querySelector('.dnote').value=d?(d.note||''):((D.noteDrafts||{})[id]||'')}
function decide(card,verdict){
  if(card.classList.contains('removed'))return;
  var id=card.dataset.id;
  if(D.noteDrafts)delete D.noteDrafts[id];
  D.reopened=D.reopened.filter(function(key){return key!==id});
  if(verdict){
    var note=card.querySelector('.dnote').value.trim(),o={id:id,verdict:verdict,frame:D.frame,snapshot:D.snapshots[id]||{rows:[]}};
    if(note)o.note=note;dec[id]=stamp(o)
  }else delete dec[id];
  sync(card);refresh()}
document.querySelectorAll('.defect').forEach(function(card){
  var box=el('div','decide');
  [['fix','чинить'],['skip','пропустить'],['false_positive','ложное срабатывание']].forEach(function(v){
    var b=el('button','vb',v[1]);b.type='button';b.dataset.verdict=v[0];b.addEventListener('click',function(){decide(card,v[0])});box.appendChild(b)});
  var n=el('input','dnote');n.type='text';n.placeholder='заметка';n.addEventListener('input',function(){var d=dec[card.dataset.id];if(d){d.frame=D.frame;if(n.value.trim())d.note=n.value.trim();else delete d.note;stamp(d);syncDecision(card);refresh()}});box.appendChild(n);
  var r=el('button','vb','снять');r.type='button';r.addEventListener('click',function(){decide(card,null)});box.appendChild(r);
  if(marks[card.dataset.id]){var x=el('button','vb','удалить метку');x.type='button';x.addEventListener('click',function(){removeMark(card.dataset.id,card)});box.appendChild(x)}
  card.appendChild(box);sync(card)});
function removeMark(id,card){delete marks[id];delete dec[id];
  if(D.noteDrafts)delete D.noteDrafts[id];
  document.querySelectorAll('.pin').forEach(function(pin){
    if(pin.dataset.mid===id||(card&&card.dataset.n&&pin.dataset.n===card.dataset.n))pin.remove()
  });
  if(card){
    card.classList.add('removed');
    card.querySelectorAll('.decide button,.decide input').forEach(function(control){control.disabled=true});
    card.appendChild(el('div','note removed-note','метка будет удалена из файла при экспорте'));
    sync(card)
  }
  refresh()}
// ── «Пометить проблему»
function pane(side){return document.querySelector('.shot[data-side="'+side+'"]')}
function size(side){return D.images[side]}
function place(side,box){var s=size(side),o=side==='impl'?D.clip:[D.rootSize.x,D.rootSize.y],w=side==='impl'?s.w:D.rootSize.w,h=side==='impl'?s.h:D.rootSize.h;
  return 'left:'+(box.x-o[0])/w*100+'%;top:'+(box.y-o[1])/h*100+'%;width:'+box.w/w*100+'%;height:'+box.h/h*100+'%'}
function toBox(side,f0,f1){var s=size(side),x0=Math.min(f0.x,f1.x),y0=Math.min(f0.y,f1.y),x1=Math.max(f0.x,f1.x),y1=Math.max(f0.y,f1.y),b;
  if(side==='impl')b={x:x0*s.w+D.clip[0],y:y0*s.h+D.clip[1],w:(x1-x0)*s.w,h:(y1-y0)*s.h};
  else b={x:D.rootSize.x+x0*D.rootSize.w,y:D.rootSize.y+y0*D.rootSize.h,w:(x1-x0)*D.rootSize.w,h:(y1-y0)*D.rootSize.h};
  return {x:Math.round(b.x),y:Math.round(b.y),w:Math.max(1,Math.round(b.w)),h:Math.max(1,Math.round(b.h))}}
function status(t){$('mark-status').textContent=t}
function showDraft(side,box,nodeId){clearDraft();draft={side:side,box:box,nodeId:nodeId||null};
  var d=el('div','mark-draft');d.setAttribute('style',place(side,box));pane(side).appendChild(d);draft.el=d;
  $('mark-form').hidden=false;$('mark-what').textContent=(side==='impl'?'реализация':'макет')+': '+(nodeId?nodeId+' · ':'')+box.w+'×'+box.h+' в ('+box.x+', '+box.y+')';$('mark-note').focus()}
function clearDraft(){if(draft&&draft.el)draft.el.remove();draft=null;$('mark-form').hidden=true;$('mark-note').value=''}
function nextId(){var id;do{id=D.markPrefix+(D.nextMark++)}while(marks[id]||D.defects.indexOf(id)>=0||dec[id]);return id}
function drawMark(id,m){var s=pane(m.side);if(!s)return;var p=el('div','pin user');p.dataset.mid=id;p.setAttribute('style',place(m.side,m.box));p.appendChild(el('b',null,'✎'));s.appendChild(p)}
$('mark-add').addEventListener('click',function(){if(!draft)return;var note=$('mark-note').value.trim();if(!note){status('Заметка обязательна: метка без постановки не принимается.');return}
  var id=nextId(),m={id:id,note:note,side:draft.side,box:draft.box,frame:D.frame,iteration:D.iteration};if(draft.nodeId)m.nodeId=draft.nodeId;marks[id]=stamp(m);
  drawMark(id,m);var c=el('div','defect user-mark');c.dataset.id=id;c.dataset.mid=id;c.appendChild(el('b',null,'✎ '+id));c.appendChild(el('div',null,note));
  var x=el('button','vb','удалить');x.type='button';x.addEventListener('click',function(){removeMark(id,null);c.remove()});c.appendChild(x);$('my-marks').appendChild(c);
  clearDraft();status('Метка '+id+' добавлена; экспортируй файл внизу страницы.');refresh()});
$('mark-cancel').addEventListener('click',function(){clearDraft();status('')});
$('mark-toggle').addEventListener('click',function(){mode=!mode;document.body.classList.toggle('marking',mode);this.classList.toggle('on',mode);
  status(mode?'Кликни по элементу на реализации (повторный клик по тому же месту — шаг наружу) или протяни рамку на любой картинке.':'')});
function candidates(f){var s=size('impl'),px=f.x*s.w+D.clip[0],py=f.y*s.h+D.clip[1],out=[];
  D.boxes.forEach(function(b,i){
    var x=Math.max(0,D.clip[0],b[1]),y=Math.max(0,D.clip[1],b[2]);
    var right=Math.min(D.clip[0]+s.w,b[1]+b[3]),bottom=Math.min(D.clip[1]+s.h,b[2]+b[4]);
    if(right>x&&bottom>y&&px>=x&&px<=right&&py>=y&&py<=bottom)
      out.push({i:i,id:b[0],box:{x:x,y:y,w:right-x,h:bottom-y},area:b[3]*b[4]})
  });
  out.sort(function(a,b){return a.area-b.area||b.i-a.i});return out}
function clickHit(side,f){
  if(side!=='impl'){status('На макете элементов для выбора нет: протяни рамку.');return}
  var s=size('impl');
  if(hit&&Math.abs(hit.f.x-f.x)*s.w<4&&Math.abs(hit.f.y-f.y)*s.h<4&&hit.list.length)hit.k=(hit.k+1)%hit.list.length;
  else{hit={f:f,list:candidates(f),k:0}}
  if(!hit.list.length){status('Под курсором нет элементов страницы: протяни рамку.');return}
  var c=hit.list[hit.k];showDraft('impl',{x:Math.round(c.box.x),y:Math.round(c.box.y),w:Math.max(1,Math.round(c.box.w)),h:Math.max(1,Math.round(c.box.h))},c.id);
  status('Выбран элемент '+(hit.k+1)+' из '+hit.list.length+'; клик в том же месте — шаг наружу.')}
function finishRect(side,f0,f1){
  if(side==='design'&&!(D.rootSize&&D.rootSize.w&&D.rootSize.h)){status('У корня кадра нет числового размера: метку на макете поставить нельзя, пометь на реализации.');return}
  var b=toBox(side,f0,f1);
  if(b.x<0||b.y<0){status('Рамка уходит в отрицательные координаты макета — такую метку файл не принимает: пометь на реализации.');return}
  showDraft(side,b,null);status('')}
document.querySelectorAll('.shot[data-side]').forEach(function(shot){
  var side=shot.dataset.side,img=shot.querySelector('img');
  img.addEventListener('dragstart',function(e){e.preventDefault()});
  function pt(ev){var r=img.getBoundingClientRect();return {x:Math.min(1,Math.max(0,(ev.clientX-r.left)/r.width)),y:Math.min(1,Math.max(0,(ev.clientY-r.top)/r.height)),cx:ev.clientX,cy:ev.clientY}}
  shot.addEventListener('pointerdown',function(ev){if(!mode||ev.button!==0)return;ev.preventDefault();drag={side:side,from:pt(ev),el:null};try{shot.setPointerCapture(ev.pointerId)}catch(e){}});
  shot.addEventListener('pointermove',function(ev){if(!drag||drag.side!==side)return;var p=pt(ev);if(!drag.el&&Math.abs(p.cx-drag.from.cx)<4&&Math.abs(p.cy-drag.from.cy)<4)return;
    if(!drag.el){drag.el=el('div','mark-draft');shot.appendChild(drag.el)}
    drag.el.setAttribute('style','left:'+Math.min(p.x,drag.from.x)*100+'%;top:'+Math.min(p.y,drag.from.y)*100+'%;width:'+Math.abs(p.x-drag.from.x)*100+'%;height:'+Math.abs(p.y-drag.from.y)*100+'%')});
  shot.addEventListener('pointerup',function(ev){if(!drag||drag.side!==side)return;var d=drag,p=pt(ev);drag=null;try{shot.releasePointerCapture(ev.pointerId)}catch(e){}
    if(d.el){d.el.remove();finishRect(side,d.from,p)}else clickHit(side,p)})});
$('export-dl').addEventListener('click',function(){var blob=new Blob([$('export-json').value],{type:'application/json'}),a=document.createElement('a');
  a.href=URL.createObjectURL(blob);a.download='verify-decisions.json';document.body.appendChild(a);a.click();a.remove();setTimeout(function(){URL.revokeObjectURL(a.href)},1000)});
function safeJSON(value){return JSON.stringify(value).replace(/</g,'\\u003c').replace(/>/g,'\\u003e').replace(/&/g,'\\u0026').replace(/\u2028/g,'\\u2028').replace(/\u2029/g,'\\u2029')}
function savedHTML(){
  var copy=document.documentElement.cloneNode(true),data=JSON.parse(JSON.stringify(D));
  data.decisionsFile=dec;data.marksFile=marks;
  data.noteDrafts=Object.create(null);
  document.querySelectorAll('.defect:not(.removed) .dnote').forEach(function(input){
    var id=input.closest('.defect').dataset.id;
    if(!dec[id]&&input.value.trim())data.noteDrafts[id]=input.value
  });
  copy.querySelector('#report-data').textContent=safeJSON(data);
  var state=copy.querySelector('#review-state');
  if(!state){state=document.createElement('script');state.type='application/json';state.id='review-state';copy.querySelector('body').appendChild(state)}
  state.textContent=safeJSON({schema:1,track:D.track,frame:D.frame,iteration:D.iteration,savedAt:new Date().toISOString(),payload:exportObj()});
  // Listeners do not survive serialization; the normal bootstrap adds the controls once.
  copy.querySelectorAll('.decide,.removed,.mark-draft,.user-mark button').forEach(function(e){e.remove()});
  copy.querySelector('#reviewer').setAttribute('value',who());
  copy.querySelector('#mark-form').hidden=true;copy.querySelector('#mark-note').value='';
  copy.querySelector('#mark-toggle').classList.remove('on');copy.querySelector('body').classList.remove('marking');
  copy.querySelector('#save-report').disabled=false;copy.querySelector('#save-status').textContent='Сохранённые решения загружены.';
  copy.querySelector('#mark-status').textContent='';
  return '<!doctype html>\n'+copy.outerHTML}
window.__forge_uiSavedHTML=savedHTML;
$('save-report').addEventListener('click',async function(){
  var button=this,status=$('save-status');
  if(draft){status.textContent='Сначала добавь или отмени незавершённую метку.';return}
  button.disabled=true;
  try{
    if(window.showSaveFilePicker){
      if(!saveHandle)saveHandle=await window.showSaveFilePicker({suggestedName:'report.reviewed.html',types:[{description:'HTML-отчёт с замечаниями',accept:{'text/html':['.html']}}]});
      var html=savedHTML(),stream=await saveHandle.createWritable();
      try{await stream.write(html);await stream.close()}catch(e){try{await stream.abort()}catch(ignored){}throw e}
      status.textContent='Сохранено: '+saveHandle.name+'. Теперь извлеки JSON скриптом.';
    }else{
      var blob=new Blob([savedHTML()],{type:'text/html;charset=utf-8'}),a=document.createElement('a'),url=URL.createObjectURL(blob);
      a.href=url;a.download='report.reviewed.html';document.body.appendChild(a);a.click();a.remove();
      setTimeout(function(){URL.revokeObjectURL(url)},1000);
      status.textContent='HTML передан браузеру для скачивания. Сохрани его в папку отчёта; затем извлеки JSON скриптом.';
    }
  }catch(e){status.textContent=e.name==='AbortError'?'Сохранение отменено. Замечания остались на странице.':'Не удалось сохранить: '+e.message;saveHandle=null}
  finally{button.disabled=false}
});
refresh()})();
