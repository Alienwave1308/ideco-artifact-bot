'use strict';
const csrf = document.querySelector('meta[name="csrf-token"]')?.content;
function notice(message) { const n=document.querySelector('#notice'); n.textContent=message; n.hidden=false; setTimeout(()=>{n.hidden=true;},6000); }
async function api(url, body, extra={}, method) {
  const response=await fetch(url,{method:method||(body===undefined?'GET':'POST'),credentials:'same-origin',headers:{'Content-Type':'application/json','X-CSRF-Token':csrf||'',...extra},body:body===undefined?undefined:JSON.stringify(body)});
  const data=await response.json();
  if(response.status===401){location.assign('/login');throw new Error('Войдите снова.');}
  if(!response.ok)throw new Error(typeof data.detail==='string'?data.detail:'Не удалось выполнить действие.');
  return data;
}
async function action(button,operation){button.disabled=true;try{await operation();}catch(e){notice(e.message);}finally{button.disabled=false;}}
document.querySelectorAll('[data-login]').forEach(button=>button.addEventListener('click',()=>action(button,async()=>{await api('/api/demo/login',{identity:button.dataset.login});location.assign('/workspace');})));
document.querySelector('#logout')?.addEventListener('click',e=>action(e.currentTarget,async()=>{await api('/api/logout',{});location.assign('/login');}));
let attempt=crypto.randomUUID(),lastPayload='';
document.querySelector('#create-job')?.addEventListener('submit',async e=>{
  e.preventDefault();const form=e.currentTarget,button=form.querySelector('button[type="submit"]');
  const body={task_kind:form.elements.task_kind.value,brief:form.elements.brief.value,source_ids:[...form.querySelectorAll('[name="source_ids"]:checked')].map(i=>i.value)};
  if(form.elements.material_type){for(const key of ['material_type','output_format','product','audience','goal','source_text'])body[key]=form.elements[key].value;}
  if(form.elements.upload_id?.value)body.upload_id=form.elements.upload_id.value;
  if(JSON.stringify(body)!==lastPayload){attempt=crypto.randomUUID();lastPayload=JSON.stringify(body);}
  button.disabled=true;const error=document.querySelector('#form-error');error.textContent='';
  try{const job=await api('/api/jobs',body,{'Idempotency-Key':attempt});location.assign('/jobs/'+encodeURIComponent(job.id));}catch(e){error.textContent=e.message;}finally{button.disabled=false;}
});
document.querySelector('#cancel-job')?.addEventListener('click',e=>action(e.currentTarget,async()=>{await api('/api/jobs/'+encodeURIComponent(e.currentTarget.dataset.job)+'/cancel',{});location.reload();}));
document.querySelector('#copy-result')?.addEventListener('click',e=>action(e.currentTarget,async()=>{await navigator.clipboard.writeText(document.querySelector('#result-text').textContent);notice('Текст скопирован.');}));
const detail=document.querySelector('[data-job-id]');
if(detail&&['queued','running'].includes(detail.dataset.jobState)){
 const timer=setInterval(async()=>{try{const job=await api('/api/jobs/'+encodeURIComponent(detail.dataset.jobId));if(job.status!==detail.dataset.jobState){clearInterval(timer);location.reload();}}catch(e){clearInterval(timer);notice(e.message);}},2000);
}
document.querySelectorAll('.limit-form').forEach(form=>form.addEventListener('submit',e=>{e.preventDefault();action(form.querySelector('button'),async()=>{await api('/api/admin/limits',{period_id:form.dataset.period,kind:form.dataset.kind,key:form.dataset.key,limit_usd:form.elements.limit_usd.value});location.reload();});}));
document.querySelectorAll('.reconcile-form').forEach(form=>form.addEventListener('submit',e=>{e.preventDefault();action(form.querySelector('button'),async()=>{const data=new FormData(form);const body={reference:data.get('reference'),unbilled:data.get('outcome')==='unbilled',provider_request_id:data.get('provider_request_id')||null};for(const key of ['input_tokens','output_tokens','cache_read_tokens','cache_write_tokens'])body[key]=Number(data.get(key));await api('/api/admin/calls/'+encodeURIComponent(form.dataset.call)+'/reconcile',body);location.reload();});}));
document.querySelectorAll('.resume-job').forEach(button=>button.addEventListener('click',()=>action(button,async()=>{await api('/api/admin/jobs/'+encodeURIComponent(button.dataset.job)+'/resume',{});location.reload();})));
document.querySelector('#rate-form')?.addEventListener('submit',e=>{e.preventDefault();const form=e.currentTarget;action(form.querySelector('button'),async()=>{const body={id:crypto.randomUUID(),provider:'synthetic',model:'demo-text-v1'};for(const [key,value]of new FormData(form))body[key]=value;await api('/api/admin/rates',body);location.reload();});});

const taskSelect=document.querySelector('#task-kind');
function toggleReview(){const label=document.querySelector('#review-source-label');if(label){label.hidden=taskSelect.value!=='review';label.querySelector('textarea').required=taskSelect.value==='review'&&!document.querySelector('[name=upload_id]')?.value;}}
taskSelect?.addEventListener('change',toggleReview);if(taskSelect)toggleReview();
document.querySelector('#retry-pipeline')?.addEventListener('click',e=>{const b=e.currentTarget;action(b,async()=>{await api('/api/jobs/'+encodeURIComponent(b.dataset.job)+'/retry',{});location.reload();});});
document.querySelector('#edit-material')?.addEventListener('submit',e=>{e.preventDefault();const form=e.currentTarget;action(form.querySelector('button'),async()=>{const draft={title:form.elements.title.value,sections:[...form.querySelectorAll('.draft-section')].map(section=>({title:section.querySelector('.section-title').value,paragraphs:[...section.querySelectorAll('.section-paragraph')].map(p=>p.value)}))};const job=await api('/api/materials/'+encodeURIComponent(form.dataset.document)+'/revise',{expected_version:Number(form.dataset.version),draft},{'Idempotency-Key':crypto.randomUUID()});location.assign('/jobs/'+encodeURIComponent(job.id));});});
document.querySelectorAll('.compare-version').forEach(button=>button.addEventListener('click',()=>action(button,async()=>{const version=await api('/api/materials/'+encodeURIComponent(button.dataset.document)+'/versions/'+encodeURIComponent(button.dataset.number));const target=document.querySelector('#version-preview');target.textContent='Версия '+version.number+'\n\n'+version.draft.title+'\n\n'+version.draft.sections.map(s=>s.title+'\n'+s.paragraphs.join('\n\n')).join('\n\n');target.hidden=false;target.scrollIntoView({block:'nearest'});})));

document.querySelector('[name=upload_id]')?.addEventListener('change',toggleReview);
document.querySelector('#upload-form')?.addEventListener('submit',e=>{e.preventDefault();const form=e.currentTarget;action(form.querySelector('button'),async()=>{const file=form.elements.file.files[0];if(!file||file.size>5000000)throw new Error('Файл должен быть не больше 5 МБ.');const types={txt:'text/plain',pdf:'application/pdf',docx:'application/vnd.openxmlformats-officedocument.wordprocessingml.document',pptx:'application/vnd.openxmlformats-officedocument.presentationml.presentation'};const type=types[file.name.split('.').pop().toLowerCase()];if(!type)throw new Error('Этот формат не поддерживается.');const response=await fetch('/api/uploads',{method:'POST',credentials:'same-origin',headers:{'Content-Type':type,'X-Filename':encodeURIComponent(file.name),'X-CSRF-Token':csrf},body:file});const result=await response.json();if(!response.ok)throw new Error(result.detail||'Не удалось загрузить файл.');location.reload();});});
document.querySelectorAll('.preview-upload').forEach(button=>button.addEventListener('click',()=>action(button,async()=>{const result=await api('/api/uploads/'+encodeURIComponent(button.dataset.upload));const preview=document.querySelector('#upload-preview');preview.textContent=result.text||'Текст не извлечён. Файл остаётся заблокированным.';preview.hidden=false;})));
document.querySelector('#preferences-form')?.addEventListener('submit',e=>{e.preventDefault();const form=e.currentTarget;action(form.querySelector('button'),async()=>{const settings=Object.fromEntries(new FormData(form));await api('/api/preferences',{expected_revision:Number(form.dataset.revision),settings},{},'PUT');notice('Настройки сохранены для новых заданий.');location.reload();});});
document.querySelector('#feedback-form')?.addEventListener('submit',e=>{e.preventDefault();const form=e.currentTarget;action(form.querySelector('button'),async()=>{const body=Object.fromEntries(new FormData(form));const payload=JSON.stringify(body);if(form.dataset.payload!==payload){form.dataset.payload=payload;form.dataset.key=crypto.randomUUID();}await api('/api/jobs/'+encodeURIComponent(form.dataset.job)+'/feedback',body,{'Idempotency-Key':form.dataset.key});location.reload();});});
document.querySelector('#approve-upload-form')?.addEventListener('submit',e=>{e.preventDefault();const form=e.currentTarget;action(form.querySelector('button'),async()=>{await api('/api/admin/uploads/'+encodeURIComponent(form.elements.upload_id.value)+'/approve',{expected_hash:form.elements.expected_hash.value,reference:form.elements.reference.value});notice('Допуск к обработке сохранён.');});});
