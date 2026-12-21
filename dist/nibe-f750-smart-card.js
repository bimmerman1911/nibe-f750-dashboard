/* NIBE Smart Control — planning card with optional HA backend. MIT. */
const finite=v=>typeof v==='number'?Number.isFinite(v):typeof v==='string'&&v.trim()!==''&&Number.isFinite(Number(v));
const stamp=v=>typeof v==='string'&&/(Z|[+-]\d{2}:\d{2})$/.test(v)?Date.parse(v):NaN;
const escapeHTML=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const chartTimestamp=v=>Number.isFinite(v)?v<1e12?v*1000:v:NaN;
const HOUR_MS=3600000;
// Forecasts carry actual simulated activity, rather than Normal permission.
export function chartActivity(rows,start,end) {
  if(!Array.isArray(rows))return null; // Legacy quarter-hour forecast.
  const result=[];
  for(const row of rows){
    const a=Math.max(start,chartTimestamp(row.start)),b=Math.min(end,chartTimestamp(row.end));
    if(!Number.isFinite(a)||!Number.isFinite(b)||b<=a||!['dhw','heat','off'].includes(row.action))continue;
    result.push({start:a,end:b,action:row.action,inline_kw:Number.isFinite(row.inline_kw)&&row.inline_kw>0?row.inline_kw:0});
  }
  result.sort((a,b)=>a.start-b.start);
  const valid=[];
  for(const r of result){const end=valid.at(-1)?.end??start;if(r.start<end-1)continue;r.start=Math.max(r.start,end);if(r.end>r.start)valid.push(r);}
  return valid;
}

export function hourlyPower(rows,now) {
  const hours=new Map();
  for(const row of rows){
    const observedEnd=Math.min(row.end,now);
    const observedSpan=observedEnd-row.start;
    const observedDuration=Number.isFinite(row.covered_seconds)?Math.min(observedSpan,row.covered_seconds*1000):observedSpan;
    const predicted=row.powerInterval??{start:row.start,end:row.end,duration:row.end-row.start};
    for(const [key,value,start,end,duration] of [
      ['actual',row.actual_kw,row.start,observedEnd,observedDuration],
      ['predicted',row.predicted_kw,predicted.start,predicted.end,predicted.duration],
    ]){
      if(![value,start,end,duration].every(Number.isFinite)||duration<=0||end<=start)continue;
      const firstHour=Math.floor(start/HOUR_MS)*HOUR_MS;
      for(let time=firstHour;time<end;time+=HOUR_MS){
        const from=Math.max(start,time),until=Math.min(end,time+HOUR_MS);
        const weight=duration*(until-from)/(end-start);
        const hour=hours.get(time)??{start:time,end:time+HOUR_MS};
        const total=hour[key]??{start:from,end:until,energy:0,duration:0};
        total.start=Math.min(total.start,from);
        total.end=Math.max(total.end,until);
        total.duration+=weight;
        total.energy+=value*weight;
        hour[key]=total;
        hours.set(time,hour);
      }
    }
  }
  return [...hours.values()].sort((a,b)=>a.start-b.start).map(hour=>{
    for(const key of ['actual','predicted']){
      const total=hour[key];
      if(total)hour[key]={start:total.start,end:total.end,kw:total.energy/total.duration};
    }
    return hour;
  });
}
export function normalizePrices(rows,{unit,currency='SEK',vat_percent=0,extra_per_kwh=0}={}) {
  if(!Array.isArray(rows)) throw Error('Timestamped Nord Pool prices are missing.');
  const u=String(unit||'').replace(/\s/g,'').toLowerCase(),curr=currency.toLowerCase();
  let scale=u===`${curr}/mwh`?.001:u===`${curr}/kwh`?1:currency==='SEK'&&['öre/kwh','ore/kwh'].includes(u)?.01:null;
  if(scale===null) throw Error('Set the price unit explicitly, for example SEK/kWh.');
  if(!finite(vat_percent)||!finite(extra_per_kwh)||Number(vat_percent)<0||Number(vat_percent)>100) throw Error('Invalid tariff settings.');
  const prices=rows.map(r=>{
    const start=stamp(r.start),end=stamp(r.end),value=r.price??r.value;
    if(!Number.isFinite(start)||!Number.isFinite(end)||end<=start||!finite(value)) throw Error('Invalid price interval or value.');
    const price=(Number(value)*scale+Number(extra_per_kwh))*(1+Number(vat_percent)/100);
    if(!Number.isFinite(price)) throw Error('Invalid converted price.');
    return {start,end,price};
  }).sort((a,b)=>a.start-b.start);
  for(let i=1;i<prices.length;i++) if(prices[i].start<prices[i-1].end) throw Error('Overlapping price intervals.');
  return prices;
}
export function normalizeForecast(rows,unit) {
  if(!['°C','°F'].includes(unit)||!Array.isArray(rows)) throw Error('An hourly weather forecast with temperature units is required.');
  const forecast=rows.map(r=>{
    const time=stamp(r.datetime),temp=r.temperature;
    if(!Number.isFinite(time)||!finite(temp)) throw Error('Invalid weather forecast point.');
    return {time,temp:unit==='°F'?(Number(temp)-32)*5/9:Number(temp)};
  }).sort((a,b)=>a.time-b.time);
  for(let i=1;i<forecast.length;i++) if(forecast[i].time===forecast[i-1].time) throw Error('Duplicate forecast timestamps.');
  return forecast;
}
export function buildTimeline(prices,weather,now=Date.now(),hours=24) {
  if(!prices.length||weather.length<2) throw Error('Prices and hourly weather are required.');
  const rows=[],limit=Math.min(now+hours*3600000,prices.at(-1).end,weather.at(-1).time);
  let cursor=now;
  while(cursor<limit-1) {
    const p=prices.find(p=>p.start<=cursor&&p.end>cursor);
    if(!p) break;
    const end=Math.min(limit,p.end,(Math.floor(cursor/900000)+1)*900000);
    const t=(cursor+end)/2;
    const next=weather.findIndex(w=>w.time>t),before=weather[next-1],after=weather[next];
    if(!before||!after||after.time-before.time>10800000) break;
    const outdoor=before.temp+(after.temp-before.temp)*(t-before.time)/(after.time-before.time);
    rows.push({start:cursor,end,dt:(end-cursor)/3600000,price:p.price,outdoor});cursor=end;
  }
  return rows;
}
// Reproduce the owner's target dependency, not a hydraulic heat allocation.
export function linkedCircuitTargets(c1Target,c2Room) {
  return {c1:finite(c1Target)?Number(c1Target):null,c2:finite(c1Target)&&finite(c2Room)?Math.min(Math.ceil(Number(c2Room)),Number(c1Target)):null};
}
export function validateModel(m) {
  if(!m||!Array.isArray(m.zones)||m.zones.length<1||m.zones.length>2) throw Error('Add a calibrated one- or two-zone model to preview a plan.');
  for(const z of m.zones) {
    for(const key of ['loss_kw_per_k','capacity_kwh_per_k','min_c','max_c','target_c','heat_share']) if(!Number.isFinite(z[key])) throw Error(`Missing zone model value: ${key}`);
    if(z.loss_kw_per_k<=0||z.capacity_kwh_per_k<=0||z.heat_share<=0||z.min_c>=z.max_c||z.target_c<z.min_c||z.target_c>z.max_c) throw Error('Invalid zone model bounds.');
  }
  for(const key of ['capacity_kwh_per_k','loss_kw_per_k','ambient_c','min_c','max_c','target_c']) if(!Number.isFinite(m.dhw?.[key])) throw Error(`Missing DHW model value: ${key}`);
  const w=m.dhw;
  if(w.capacity_kwh_per_k<=0||w.loss_kw_per_k<0||w.min_c>=w.max_c||w.target_c<w.min_c||w.target_c>w.max_c) throw Error('Invalid hot-water model bounds.');
  for(const key of ['heat_low_kw','heat_high_kw','dhw_high_kw','low_hz','high_hz','supply_c','dhw_supply_c','inline_step_kw','min_on_minutes','min_off_minutes','min_mode_minutes']) if(!Number.isFinite(m[key])||m[key]<0) throw Error(`Missing or invalid plant model value: ${key}`);
  if(m.heat_low_kw<=0||m.heat_high_kw<m.heat_low_kw||m.dhw_high_kw<=0||m.high_hz<m.low_hz||m.low_hz<=0||m.inline_step_kw<=0||m.inline_step_kw>6.5) throw Error('Invalid compressor/inline capacity model.');
  if(m.low_hz*(.0161+.000208*(m.supply_c-45))<=0||m.high_hz*(.0161+.000208*(m.dhw_supply_c-45))<=0) throw Error('Invalid power-model temperature.');
  for(const draw of m.dhw.draws||[]) if(!Number.isFinite(stamp(draw.at))||!Number.isFinite(draw.kwh)||draw.kwh<0) throw Error('Invalid hot-water demand event.');
  for(const z of m.zones) if(z.internal_gain_kw!==undefined&&!Number.isFinite(z.internal_gain_kw)) throw Error('Invalid internal heat gain.');
  return m;
}
const compressorPower=(hz,bt12)=>hz*(.0161+.000208*(bt12-45));
const within=(v,lo,hi)=>v>=lo-1e-7&&v<=hi+1e-7;
export function planHeat(slots,model,initial,{beam=600}={}) {
  validateModel(model);
  if(!slots.length||slots.reduce((a,s)=>a+s.dt,0)<(model.min_horizon_hours??6)) return {status:'insufficient',message:'Not enough continuous prices and weather for a plan.',steps:[]};
  if(!initial||initial.temps?.length!==model.zones.length||!initial.temps.every(finite)||!finite(initial.water)) return {status:'missing',message:'Current room and tank temperatures are required.',steps:[]};
  const draws=slots.map(s=>(model.dhw.draws||[]).filter(d=>stamp(d.at)>=s.start&&stamp(d.at)<s.end).reduce((sum,d)=>{
    if(!finite(d.kwh)||Number(d.kwh)<0) throw Error('Invalid hot-water demand event.');return sum+Number(d.kwh);
  },0));
  const share=model.zones.reduce((sum,z)=>sum+z.heat_share,0);
  const base=[{mode:'off',q:0,p:0,hz:0},{mode:'heat',q:model.heat_low_kw,p:compressorPower(model.low_hz,model.supply_c),hz:model.low_hz},{mode:'heat',q:model.heat_high_kw,p:compressorPower(model.high_hz,model.supply_c),hz:model.high_hz},{mode:'dhw',q:model.dhw_high_kw,p:compressorPower(model.high_hz,model.dhw_supply_c),hz:model.high_hz}];
  const solve=(allowInline,width=beam)=>{
    const actions=allowInline?[...base.map(a=>({...a,inline:0})),...base.filter(a=>a.mode!=='off').map(a=>({...a,inline:model.inline_step_kw})),{mode:'heat',q:0,p:0,hz:0,inline:model.inline_step_kw},{mode:'dhw',q:0,p:0,hz:0,inline:model.inline_step_kw}]:base.map(a=>({...a,inline:0}));
    let states=[{temps:initial.temps.map(Number),water:Number(initial.water),on:!!initial.running,mode:initial.running?(initial.mode==='dhw'?'dhw':'heat'):'off',run:initial.running?0:model.min_on_minutes,off:initial.running?0:model.min_off_minutes,modeTime:model.min_mode_minutes,cost:0,aux:0,starts:0,parent:null}];
    for(let i=0;i<slots.length;i++) {
      const s=slots[i],next=new Map();
      for(const prev of states) for(const action of actions) {
        const on=action.hz>0;
        if(on&&!prev.on&&prev.off<model.min_off_minutes-1e-8) continue;
        if(!on&&prev.on&&prev.run<model.min_on_minutes-1e-8) continue;
        if(prev.mode!=='off'&&action.mode!=='off'&&prev.mode!==action.mode&&prev.modeTime<model.min_mode_minutes-1e-8) continue;
        const temps=model.zones.map((z,j)=>{
          const decay=Math.exp(-z.loss_kw_per_k/z.capacity_kwh_per_k*s.dt);
          const q=(action.mode==='heat'?(action.q+action.inline)*z.heat_share/share:0)+(Number(z.internal_gain_kw)||0);
          return s.outdoor+(prev.temps[j]-s.outdoor)*decay+q/z.loss_kw_per_k*(1-decay);
        });
        const beforeDraw=prev.water-draws[i]/model.dhw.capacity_kwh_per_k;
        const water=beforeDraw+((action.mode==='dhw'?action.q+action.inline:0)-model.dhw.loss_kw_per_k*(prev.water-model.dhw.ambient_c))*s.dt/model.dhw.capacity_kwh_per_k;
        if(!temps.every((v,j)=>within(v,model.zones[j].min_c,model.zones[j].max_c))||!within(beforeDraw,model.dhw.min_c,model.dhw.max_c)||!within(water,model.dhw.min_c,model.dhw.max_c)) continue;
        const node={temps,water,on,mode:action.mode,run:on?Math.min(model.min_on_minutes,prev.on?prev.run+s.dt*60:s.dt*60):0,off:on?0:Math.min(model.min_off_minutes,prev.off+s.dt*60),modeTime:action.mode===prev.mode?Math.min(model.min_mode_minutes,prev.modeTime+s.dt*60):s.dt*60,cost:prev.cost+(action.p+action.inline)*s.dt*s.price,aux:prev.aux+action.inline*s.dt,starts:prev.starts+Number(on&&!prev.on),parent:prev,step:{...s,action:action.mode,hz:action.hz,compressor_kw:action.p,heat_kw:action.q,inline_kw:action.inline,temps,water}};
        const key=[...temps.map(v=>Math.round(v*20)),Math.round(water*4),action.mode,on,Math.round(node.run),Math.round(node.off),Math.round(node.modeTime)].join('/');
        const old=next.get(key);
        if(!old||node.aux<old.aux-1e-8||(Math.abs(node.aux-old.aux)<1e-8&&(node.cost<old.cost-1e-8||Math.abs(node.cost-old.cost)<1e-8&&node.starts<old.starts))) next.set(key,node);
      }
      const progress=(i+1)/slots.length;
      const rank=n=>n.cost+progress**4*(model.zones.reduce((sum,z,j)=>sum+Math.max(0,z.target_c-n.temps[j])**2*50,0)+Math.max(0,model.dhw.target_c-n.water)**2*2);
      const ordered=[...next.values()].sort((a,b)=>allowInline&&Math.abs(a.aux-b.aux)>1e-8?a.aux-b.aux:rank(a)-rank(b));
      // Retain different storage levels: a cheap, depleted tank must not crowd
      // every preheated candidate out of the beam before a known shower draw.
      const diverse=new Map();
      for(const n of ordered) {
        const stored=model.zones.reduce((sum,z,j)=>sum+(n.temps[j]-z.min_c)*z.capacity_kwh_per_k,0);
        const bucket=`${n.mode}/${Math.floor(n.water/2)}/${Math.floor(stored/2)}`;
        if(!diverse.has(bucket))diverse.set(bucket,n);
      }
      states=[...diverse.values()].slice(0,width);const retained=new Set(states);
      for(const n of ordered)if(states.length<width&&!retained.has(n))states.push(n);
      if(!states.length) return null;
    }
    const final=states.filter(n=>n.temps.every((v,j)=>v>=model.zones[j].target_c-1e-7)&&n.water>=model.dhw.target_c-1e-7).sort((a,b)=>a.aux-b.aux||a.cost-b.cost||a.starts-b.starts)[0];
    if(!final) return null;
    const steps=[];for(let n=final;n.parent;n=n.parent) steps.push(n.step);steps.reverse();
    return {steps,cost:final.cost,auxiliary_kwh:final.aux,starts:final.starts};
  };
  const compressorOnly=solve(false)||solve(false,beam*3);
  const chosen=compressorOnly||solve(true);
  if(!chosen) return {status:'infeasible',message:'No feasible plan found within the configured comfort, reserve and capacity limits.',steps:[]};
  const electrical=chosen.steps.reduce((sum,s)=>sum+(s.compressor_kw+s.inline_kw)*s.dt,0);
  return {status:'preview',...chosen,electrical_kwh:electrical,compressorOnly:!!compressorOnly,message:compressorOnly?'A compressor-only plan was found.':'No compressor-only plan found by the bounded search; this candidate uses inline heat.'};
}

const round=(v,n=1)=>finite(v)?new Intl.NumberFormat(undefined,{maximumFractionDigits:n}).format(v):'—';
const clock=(t,tz)=>new Intl.DateTimeFormat(undefined,{timeZone:tz,hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).format(t);
const when=(t,tz)=>new Intl.DateTimeFormat(undefined,{timeZone:tz,day:'numeric',month:'short',hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).format(t);
const temperature=s=>!s||!finite(s.state)?null:s.attributes?.unit_of_measurement==='°C'?Number(s.state):s.attributes?.unit_of_measurement==='°F'?(Number(s.state)-32)*5/9:null;
const dateAt=(t,tz)=>new Intl.DateTimeFormat('sv-SE',{timeZone:tz,year:'numeric',month:'2-digit',day:'2-digit'}).format(t);
const tomorrow=date=>{const [y,m,d]=date.split('-').map(Number);return new Date(Date.UTC(y,m-1,d+1)).toISOString().slice(0,10);};
export async function fetchMarket(hass,config,registry,weatherId,priceId) {
  const tz=hass.config?.time_zone||'Europe/Stockholm',currency=config.currency||'SEK',tariff=config.tariff||{};
  const weatherResult=await hass.callWS({type:'call_service',domain:'weather',service:'get_forecasts',service_data:{entity_id:weatherId,type:'hourly'},return_response:true});
  const response=weatherResult.response||weatherResult;
  const weatherAttrs=hass.states[weatherId]?.attributes||{};
  const weather=normalizeForecast(response[weatherId]?.forecast,weatherAttrs.temperature_unit);
  if(weather[0]?.time>Date.now()&&weather[0].time-Date.now()<=5400000&&finite(weatherAttrs.temperature)) {
    weather.unshift({time:Date.now(),temp:weatherAttrs.temperature_unit==='°F'?(Number(weatherAttrs.temperature)-32)*5/9:Number(weatherAttrs.temperature)});
  }
  const attrs=hass.states[priceId]?.attributes||{};
  let prices,unpublished=false;
  if(Array.isArray(attrs.raw_today)&&attrs.raw_today.length) {
    const rows=[...attrs.raw_today,...(attrs.tomorrow_valid===false?[]:attrs.raw_tomorrow||[])];
    prices=normalizePrices(rows,{currency,unit:config.price_unit||attrs.unit_of_measurement,...tariff});
    unpublished=!(attrs.tomorrow_valid!==false&&attrs.raw_tomorrow?.length);
  } else {
    const entry=config.nordpool_entry||registry.find(e=>e.entity_id===priceId)?.config_entry_id;
    if(!entry) throw Error('Choose a Nord Pool sensor or set nordpool_entry.');
    const date=dateAt(Date.now(),tz),area=config.area||'SE3';
    const get=async day=>{
      const result=await hass.callWS({type:'call_service',domain:'nordpool',service:'get_prices_for_date',service_data:{config_entry:entry,date:day,areas:[area],currency},return_response:true});
      const payload=result.response||result;
      if(!Array.isArray(payload[area])) throw Error('Nord Pool returned no prices for the chosen area.');
      return payload[area];
    };
    const today=await get(date);let next=[];
    try{next=await get(tomorrow(date));}catch{unpublished=true;}
    prices=normalizePrices([...today,...next],{currency,unit:`${currency}/MWh`,...tariff});
  }
  return {weather,prices,unpublished,currency,tz,fetchedAt:Date.now()};
}

function backendControl(states={}) {
  const entry=Object.entries(states).find(([id,s])=>id.startsWith('switch.')&&s.attributes?.controller_domain==='nibe_f750');
  const id=entry?.[0]||(states['switch.nibe_smart_control']?'switch.nibe_smart_control':'input_boolean.nibe_smart_control_enabled');
  const state=states[id];
  const inline=Object.entries(states).find(([key,s])=>key.startsWith('switch.')&&s.attributes?.nibe_inline_requests===true);
  const heating=Object.entries(states).find(([key,s])=>key.startsWith('switch.')&&s.attributes?.nibe_space_heating===true);
  return {id,state,inline,heating,status:id.startsWith('switch.')?state?.attributes?.status:states['sensor.nibe_smart_control_status']?.state};
}

function settingToggle(id,label,entity,onLabel,offLabel) {
  if(!entity)return '';
  const mode=entity[1].state,available=['on','off'].includes(mode);
  return `<button id="${id}" class="setting-toggle" type="button" role="switch"
    aria-label="${label}" aria-checked="${mode==='on'}" ${available?'':'disabled'}>
    <span class="setting-track" aria-hidden="true"></span>
    <span class="setting-text"><span>${label}</span>
    <strong class="setting-status">${available?(mode==='on'?onLabel:offLabel):'Unavailable'}</strong></span>
  </button>`;
}
const journalLogo=new URL('./plan-journal-logo.jpg',import.meta.url).href;
const style=`
.cost-fact .label:first-child{font-weight:600}
.cost-fact dl{display:grid;gap:6px;margin:8px 0}
.cost-fact dt{font-size:11px;color:#526674}
.cost-fact dd{margin:1px 0 0;font-size:15px;font-weight:650;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.cost-fact dd small{display:block;color:#526674;font-size:10px;font-weight:400}
.cost-fact details{margin:4px 0 0;font-size:11px;line-height:1.45}
.cost-fact summary{padding:4px 0}
.cost-fact details span{display:block;margin:4px 0;font-variant-numeric:tabular-nums}
.controls{display:flex;flex-wrap:wrap;justify-content:center;align-items:stretch;gap:8px;margin-top:18px}
.controls>button{flex:1 1 70px;max-width:132px;min-height:44px;padding:7px;line-height:1.2;font-size:12px}
.controls>.setting-toggle{display:inline-flex;flex-basis:108px;max-width:150px;align-items:center;justify-content:center;gap:6px;text-align:left;color:#233747;background:#fff;border-color:#cbd9df}
.setting-toggle:focus-visible{outline:2px solid #286e59;outline-offset:2px}
.setting-toggle:disabled{opacity:.65;cursor:default}
.setting-text{display:grid;gap:2px}
.setting-status{font-size:11px;color:#526674}
.setting-track{flex:0 0 26px;height:16px;border-radius:10px;background:#667885;position:relative}
.setting-track::after{content:'';position:absolute;top:3px;left:3px;width:10px;height:10px;border-radius:50%;background:#fff}
.setting-toggle[aria-checked="true"] .setting-track{background:#286e59}
.setting-toggle[aria-checked="true"] .setting-track::after{transform:translateX(10px)}
.setting-toggle[aria-checked="true"] .setting-status{color:#286e59}
@container(max-width:430px){
  .controls:has(#inline-heater):has(#space-heating){display:grid;grid-template-columns:repeat(2,minmax(0,1fr));grid-template-areas:"inline heating" "control refresh"}
  .controls:has(#space-heating)>button{max-width:none}
  #inline-heater{grid-area:inline}#space-heating{grid-area:heating}#control{grid-area:control}#refresh{grid-area:refresh}
}
.plan-journal{margin-bottom:18px}.plan-journal p{overflow-wrap:anywhere}
.journal-heading{display:flex;align-items:flex-start;justify-content:space-between;gap:10px}
.journal-heading h2{margin-bottom:5px}
.journal-logo{flex:0 0 auto;width:56px;width:clamp(48px,15cqi,66px);aspect-ratio:1;overflow:hidden}
.journal-logo img{display:block;width:100%;height:100%;object-fit:cover;transform:scale(1.2)}
@container(max-width:320px){.controls{gap:6px}}
.interactive-chart svg{touch-action:pan-y;cursor:crosshair;outline-offset:3px}.chart-heading{display:flex;align-items:center;gap:8px;margin-bottom:8px}.chart-heading h2{margin:0}.chart-heading button{padding:5px 9px;font-size:12px}.chart-span{font-size:11px;color:#617584;margin-left:auto;white-space:nowrap}.chart-inspector{min-height:40px;font-size:11px;color:#496171;line-height:1.6;padding:8px 0;overflow-wrap:anywhere}.chart-options{margin:0;font-size:11px}.chart-choices{display:flex;flex-wrap:wrap;gap:0 14px}.chart-choices label{display:flex;align-items:center;gap:6px;margin:0;min-height:42px;font-size:11px}.chart-choices input{width:17px;height:17px;accent-color:#286e59}svg [data-point-label]{font-size:9px;paint-order:stroke;stroke:#fff;stroke-width:3px;fill:#233747} :host{display:block;font-family:Inter,system-ui,sans-serif;color:#233747;container-type:inline-size;color-scheme:light}*{box-sizing:border-box}ha-card{display:block;background:#fff;border:1px solid #dbe6e9;border-radius:22px;overflow:hidden}header{padding:22px 24px;display:flex;align-items:center;justify-content:space-between;border-bottom:1px solid #e7edef;gap:14px}h1{font-size:22px;letter-spacing:-.03em;margin:4px 0;font-weight:600}h2{font-size:14px;margin:0 0 12px}p{font-size:12px;color:#617584;line-height:1.6;margin:8px 0}.eyebrow{color:#497c6b;font-size:10px;letter-spacing:.15em;font-weight:700}.badge{font-size:11px;white-space:nowrap;color:#876320;background:#fff8e9;border:1px solid #eadab8;border-radius:20px;padding:7px 10px}.body{padding:22px 24px}.facts{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin-bottom:20px}.fact{padding:14px;background:#f7f9fa;border-radius:12px}.label{font-size:11px;color:#647b89}.value{font-size:22px;letter-spacing:-.04em;margin-top:7px}.value small{font-size:11px;letter-spacing:0}.plots{display:grid;grid-template-columns:1fr;gap:18px}.plot{border:1px solid #e1e9ed;border-radius:15px;padding:16px;min-width:0}svg{width:100%;height:auto;display:block}svg text{font-family:inherit;font-size:10px;fill:#647b89}.legend{display:flex;gap:14px;flex-wrap:wrap;font-size:11px;color:#647b89}.legend i{display:inline-block;width:9px;height:9px;border-radius:3px;margin-right:5px}.zone .value{display:block;font-weight:600}.zone .value~.label{margin-top:6px}.schedule{width:100%;border-collapse:collapse;font-size:12px;margin-top:8px}.schedule td,.schedule th{text-align:left;padding:10px 6px;border-bottom:1px solid #edf1f3}.schedule th{font-size:10px;color:#647b89;font-weight:500}details{margin-top:18px;font-size:12px;color:#617584}summary{cursor:pointer;padding:6px 0}button,select{font:inherit;color:#286e59;background:#f0f8f4;border:1px solid #c6ded3;border-radius:10px;padding:9px 12px;cursor:pointer;max-width:100%;min-height:42px}select{background:#fff;width:100%;color:#233747}label{display:block;font-size:12px;margin:12px 0 6px}.error{background:#fff8eb;border:1px solid #efdfbf;padding:14px;border-radius:12px;margin-bottom:16px}.empty{padding:18px;border:1px dashed #ccdce2;border-radius:12px}@container(max-width:600px){header,.body{padding:16px}.facts{gap:8px}.fact{padding:12px}.value{font-size:19px}h1{font-size:20px}.badge{font-size:10px;padding:6px}.schedule td{font-size:11px}}`;
if(globalThis.customElements&&!customElements.get('nibe-f750-smart-card')) {
  class F750SmartCard extends HTMLElement {
    constructor(){super();this.attachShadow({mode:'open'});this._busy=false;this._charts={};this._chartData={};try{this._charts=JSON.parse(localStorage.getItem('nibe-f750-chart-preferences')||'{}');}catch{}}
    setConfig(c){this.config={area:'SE3',currency:'SEK',horizon_hours:24,...c};this._registry=null;this._lastFetch=0;this._market=null;this._plan=null;this._initial=null;this._slots=[];this._telemetry=null;this._error='';this.render();this.refresh();}
    set hass(h){
      this._hass=h;this.refreshIndoorHistory();this.refresh();
      const b=backendControl(h.states),{forecast,plan_journal}=this.forecastAttributes();
      const currentJournal=plan_journal?.[0];
      const journalRevision=currentJournal?`${currentJournal.time}:${currentJournal.narrated}`:'';
      const electricity=this.electricityData(),daily=electricity?.daily;
      const signature=[b.id,b.state?.state,b.status,b.state?.attributes?.control?.inline_heat?.state,b.inline?.[0],b.inline?.[1]?.state,b.heating?.[0],b.heating?.[1]?.state,b.state?.attributes?.control?.mode,...['sensor.ovanvaning_temperature','sensor.nedervaning_temperature','number.vp_heating_offset_climate_system_1','number.vp_heating_offset_climate_system_2','sensor.vp_power_internal_add_heat'].map(id=>h.states?.[id]?.state),forecast?.generated_at,forecast?.status,journalRevision,electricity?.updated_at,daily?.start,daily?.smart_sek,daily?.default_sek,daily?.smart_partial,daily?.default_partial,daily?.smart_kwh,daily?.default_kwh,daily?.recorded_sek,daily?.projected_sek,daily?.default_raw_sek,daily?.comparison?.volume_sek,daily?.comparison?.reserve_sek,daily?.comparison?.basis,daily?.comparison_reason].join('/');
      if(signature!==this._controlSignature){this._controlSignature=signature;this.render();}
    }
    connectedCallback(){this._timer=setInterval(()=>{this.refresh();this.refreshIndoorHistory();this.render();},60000);this._resize=new ResizeObserver(entries=>{const width=Math.round(entries[0].contentRect.width);if(width!==this._width){this._width=width;this.render();}});this._resize.observe(this);}
    disconnectedCallback(){clearInterval(this._timer);this._resize?.disconnect();}
    getCardSize(){return 12;}
    getGridOptions(){return {columns:24,min_columns:6,rows:12};}
    static getStubConfig(){return {type:'custom:nibe-f750-smart-card'};}
    async refresh(force=false){
      if(!this.config||!this._hass||this._busy||(!force&&Date.now()-this._lastFetch<900000))return;
      this._busy=true;this._error='';
      try {
        if(this.config.demo) {
          const d=this.config.demo_data;if(!d)throw Error('Demo data is missing.');
          this._market={prices:normalizePrices(d.prices,{unit:`${this.config.currency}/kWh`,currency:this.config.currency}),weather:normalizeForecast(d.weather,'°C'),currency:this.config.currency,tz:'Europe/Stockholm',unpublished:false,fetchedAt:Date.now()};
          this._initial=d.initial;
        } else {
          this._registry=this._registry||await this._hass.callWS({type:'config/entity_registry/list'});
          const devices=await this._hass.callWS({type:'config/device_registry/list'});
          const pumps=devices.filter(d=>this._registry.some(e=>e.platform==='myuplink'&&e.device_id===d.id));
          const match=pumps.filter(d=>/f\s*750/i.test(`${d.model||''} ${d.name||''}`));
          const device=this.config.device_id||this._device||(match.length===1?match[0].id:pumps.length===1?pumps[0].id:null);
          this._pumps=pumps;this._device=device;
          this._weathers=this._registry.filter(e=>e.entity_id.startsWith('weather.')&&!e.disabled_by);
          const smhi=this._weathers.filter(e=>e.platform==='smhi');
          const weatherId=this.config.weather_entity||this._weather||(smhi.length===1?smhi[0].entity_id:this._weathers.length===1?this._weathers[0].entity_id:null);
          this._weather=weatherId;
          const defaultPrice='sensor.nordpool_kwh_se3_sek_3_10_025';
          this._priceEntities=this._registry.filter(e=>e.platform==='nordpool'&&e.entity_id.startsWith('sensor.')&&!e.disabled_by&&(/\/kwh/i.test(this._hass.states[e.entity_id]?.attributes?.unit_of_measurement||'')||this._hass.states[e.entity_id]?.attributes?.raw_today));
          const priceId=this.config.price_entity||this._price||(this._hass.states[defaultPrice]?defaultPrice:this._priceEntities.length===1?this._priceEntities[0].entity_id:null);this._price=priceId;
          if(!weatherId)throw Error('Choose an hourly weather entity. Add the built-in SMHI integration if needed.');
          if(!priceId&&!this.config.nordpool_entry)throw Error('Choose the Nord Pool price sensor.');
          this._market=await fetchMarket(this._hass,this.config,this._registry,weatherId,priceId);
          const rows=this._registry.filter(e=>e.platform==='myuplink'&&e.device_id===device&&!e.disabled_by);
          const point=id=>rows.find(e=>String(e.unique_id).endsWith(`-${id}`))?.entity_id;
          const temp=id=>temperature(this._hass.states[id]);
          const m=this.config.model;
          this._initial={temps:(m?.zones||[{},{}]).map((z,i)=>temp(z.temperature_entity||(i===0?'sensor.ovanvaning_temperature':'sensor.nedervaning_temperature'))),water:(temp(point('40013'))!==null&&temp(point('40014'))!==null)?(temp(point('40013'))+temp(point('40014')))/2:null,running:Number(this._hass.states[point('43136')]?.state)>0,mode:/hot water/i.test(this._hass.states[point('49994')]?.state||'')?'dhw':'heat'};
          this._linkedTargets=linkedCircuitTargets(this._hass.states['input_number.set_temp_c1']?.state,temp('sensor.nedervaning_temperature'));
          this._telemetry={targets:['input_number.set_temp_c1','input_number.set_temp_c2'].map(id=>this._hass.states[id]?.state),offsets:['number.vp_heating_offset_climate_system_1','number.vp_heating_offset_climate_system_2'].map(id=>this._hass.states[id]?.state),legacy:['sensor.thermostat_comp_c1','sensor.thermostat_comp_c2'].map(id=>this._hass.states[id]?.state)};
          if(!device)throw Error('Choose the myUplink heat pump.');
        }
        const slots=buildTimeline(this._market.prices,this._market.weather,Date.now(),this.config.horizon_hours);
        this._slots=slots;
        this._plan=!this.config.demo&&this.config.model?.zones?.length===2?{status:'coupled',steps:[],message:'Forecast recommendations are provided by the integration backend.'}:this.config.model?planHeat(slots,this.config.model,this._initial):null;
        this._lastFetch=Date.now();
      } catch(e){this._plan=null;this._slots=[];this._market=null;this._initial=null;this._error=e.message;this._lastFetch=Date.now();}
      finally{this._busy=false;this.render();}
    }
    electricityData(){return Object.values(this._hass?.states||{}).find(s=>s.attributes?.controller_domain==='nibe_f750'&&s.attributes?.electricity)?.attributes?.electricity;}
    planIsActive(forecast){
      if(this.config.demo)return true;
      const b=backendControl(this._hass?.states),age=Date.now()/1000-forecast?.generated_at,now=Date.now()/1000;
      return b.state?.state==='on'&&b.status==='Running'&&b.state?.attributes?.control?.mode==='Adaptive'&&age>=-5&&age<=1200&&forecast?.steps?.some(s=>Number.isFinite(s.start)&&s.start<=now&&s.end>now);
    }
    chartState(kind){if(!this._charts||typeof this._charts!=='object')this._charts={};if(!this._charts[kind]||typeof this._charts[kind]!=='object')this._charts[kind]={};return this._charts[kind];}
    chartBounds(kind,start,end){
      const state=this.chartState(kind);state.full=[start,end];
      if(!state.range)return [start,end];
      const span=Math.min(end-start,Math.max(3600000,state.range[1]-state.range[0]));
      const lo=Math.max(start,Math.min(end-span,state.range[0]));
      return state.range=[lo,lo+span];
    }
    chartWindow(kind,span,center){
      const state=this.chartState(kind),d=this._chartData[kind];if(!d)return;
      const [lo,hi]=state.full;span=Math.min(hi-lo,Math.max(3600000,span));
      const start=Math.max(lo,Math.min(hi-span,center-span/2));
      state.range=[start,start+span];this.render();
    }
    chartShell(kind,title,svg,data){
      this._chartData[kind]=data;const state=this.chartState(kind);
      const choices=kind==='price'?[['price','Price'],['predicted','Predicted kW'],['actual','Observed kW estimate'],['schedule','Schedule colours'],['inline','Inline estimate']]
        :kind==='indoor'?[['c1','C1 · Upstairs'],['c2','C2 · Downstairs']]:null;
      const options=choices?`<details class="chart-options" ${state.options?'open':''}><summary>Data & labels</summary>
        <div class="chart-choices">${[...choices,['labels','Point labels']].map(([key,label])=>`<label><input type="checkbox" data-option="${key}" ${(key==='labels'?state.labels:state[key]!==false)?'checked':''}>${label}</label>`).join('')}</div></details>`:'';
      return `<div class="interactive-chart" data-chart="${kind}">
        <div class="chart-heading"><h2>${title}</h2><span class="chart-span">${round((data.end-data.start)/3600000,1)} h</span><button type="button" data-nav="reset">Reset</button></div>
        ${svg.replace('<svg ','<svg tabindex="0" ').replace('</svg>',`<line data-crosshair visibility="hidden" y1="${data.top}" y2="${data.height-data.bottom}" stroke="#647b89" stroke-dasharray="3 3"/></svg>`)}
        <div class="chart-inspector" aria-live="polite">Tap or hover to inspect</div>${options}</div>`;
    }
    inspectChart(kind,time){
      const d=this._chartData[kind],root=this.shadowRoot.querySelector(`[data-chart="${kind}"]`);if(!d||!root)return;
      const rows=d.points.filter(r=>r.end>d.start&&r.start<d.end);if(!rows.length)return;
      const row=rows.find(r=>r.start<=time&&r.end>time)||rows.reduce((a,b)=>Math.abs(b.start-time)<Math.abs(a.start-time)?b:a);
      this.chartState(kind).selected=row.start;
      const c=this.chartState(kind),values=[];
      if(kind==='price'){
        if(c.price!==false&&Number.isFinite(row.price))values.push(`Price ${round(row.price,3)} SEK/kWh`);
        const hour=d.power.find(h=>h.start<=row.start&&h.end>row.start);
        if(c.predicted!==false&&hour?.predicted)values.push(`Planned avg ${round(hour.predicted.kw,2)} kW`);
        if(c.actual!==false&&row.start<Date.now()&&hour?.actual)values.push(`Observed avg estimate ${round(hour.actual.kw,2)} kW`);
        const estimate=chartActivity(row.inline_estimate,row.start,row.end);
        const inlineKw=estimate?.length
          ? estimate.reduce((sum,s)=>sum+s.inline_kw*(s.end-s.start),0)/(row.end-row.start)
          : row.inline_kw;
        if(c.inline!==false&&Number.isFinite(inlineKw))values.push(`Inline estimate ${round(inlineKw,2)} kW`);
        if(c.schedule!==false){
          const activity=chartActivity(row.activity,row.start,row.end);
          if(row.inactive)values.push('Schedule inactive');
          else if(activity){for(const mode of ['dhw','heat','off']){const seconds=activity.filter(s=>s.action===mode).reduce((n,s)=>n+(s.end-s.start)/1000,0);if(seconds>0)values.push(`${mode==='dhw'?'DHW':mode==='heat'?'Heating':row.spaceHeatingOff?'Idle':'Coast'} ${seconds<60?round(seconds,1)+' s':round(seconds/60,1)+' min'}`);}}
          else if(row.action)values.push(row.action==='off'?'Coast':row.action==='dhw'?'DHW':'Heating');
        }
      } else if(kind==='indoor'){for(const key of ['c1','c2'])if(c[key]!==false&&Number.isFinite(row[key]))values.push(`${key.toUpperCase()} ${round(row[key],2)} °C`);values.push(row.start>Date.now()?'Plan prediction':'Recorded');
      } else values.push(`${round(row.outdoor,2)} °C`);
      root.querySelector('.chart-inspector').textContent=`${clock(row.start,d.tz)}–${clock(row.end,d.tz)} · ${values.join(' · ')||'No selected data available'}`;
      const selectedTime=Math.max(d.start,Math.min(d.end,row.sampleTime??row.start));
      const line=root.querySelector('[data-crosshair]'),x=d.left+(selectedTime-d.start)/(d.end-d.start)*(d.width-d.left-d.right);
      line.setAttribute('x1',x);line.setAttribute('x2',x);line.setAttribute('visibility','visible');
    }
    bindCharts(){
      for(const root of this.shadowRoot.querySelectorAll('[data-chart]')){
        const kind=root.dataset.chart,d=this._chartData[kind],state=this.chartState(kind),svg=root.querySelector('svg');
        if(kind!=='weather')for(const line of root.querySelectorAll('[data-series]'))line.style.display=state[line.dataset.series]===false?'none':'';
        for(const bar of root.querySelectorAll('rect[data-schedule]'))bar.style.display=state.price===false?'none':'';
        const reset=()=>{state.range=null;delete state.selected;this.render();};
        root.querySelector('[data-nav="reset"]').onclick=reset;
        const options=root.querySelector('.chart-options');
        if(options)options.ontoggle=e=>{if(e.target.isConnected)state.options=e.target.open;};
        root.querySelectorAll('[data-option]').forEach(input=>input.onchange=()=>{state[input.dataset.option]=input.checked;try{localStorage.setItem('nibe-f750-chart-preferences',JSON.stringify(Object.fromEntries(Object.entries(this._charts).map(([k,v])=>[k,Object.fromEntries(Object.entries(v).filter(([key])=>!['full','range','selected','options'].includes(key)))]))));}catch{}this.render();});
        const timeAt=x=>d.start+Math.max(0,Math.min(1,(x-svg.getBoundingClientRect().left)/svg.getBoundingClientRect().width*d.width/(d.width-d.left-d.right)-d.left/(d.width-d.left-d.right)))*(d.end-d.start);
        svg.onpointermove=e=>{if(!this._gesture)this.inspectChart(kind,timeAt(e.clientX));};
        svg.onpointerdown=e=>{
          if(e.pointerType==='mouse'&&e.button!==0)return;
          this.setPointerCapture(e.pointerId);
          if(!this._gesture)this._gesture={kind,points:new Map(),start:e.clientX,y:e.clientY,bounds:[d.start,d.end],pixels:svg.getBoundingClientRect().width*(d.width-d.left-d.right)/d.width};
          const g=this._gesture;if(g.kind!==kind)return;
          g.points.set(e.pointerId,e.clientX);
          if(g.points.size===2){g.distance=Math.abs([...g.points.values()][1]-[...g.points.values()][0]);g.pinch=true;}
          this.inspectChart(kind,timeAt(e.clientX));
        };
        svg.ondblclick=reset;
        svg.onwheel=e=>{if(!e.ctrlKey&&!e.metaKey)return;e.preventDefault();this.chartWindow(kind,(d.end-d.start)*(e.deltaY>0?1.3:.77),timeAt(e.clientX));};
        svg.onkeydown=e=>{
          if(['+','=','-','ArrowLeft','ArrowRight','Escape'].includes(e.key))e.preventDefault();
          if(['+','=','-'].includes(e.key))this.chartWindow(kind,(d.end-d.start)*(e.key==='-'?2:.5),(d.start+d.end)/2);
          if(e.key==='Escape'){delete state.selected;this.render();}
          if(['ArrowLeft','ArrowRight'].includes(e.key)){const rows=d.points.filter(r=>r.end>d.start&&r.start<d.end),i=rows.findIndex(r=>r.start===state.selected);const next=rows[Math.max(0,Math.min(rows.length-1,(i<0?0:i)+(e.key==='ArrowLeft'?-1:1)))];if(next)this.inspectChart(kind,next.start);}
        };
        if(options&&state.labels){
          const powerKey=kind==='price'&&state.price===false?(state.predicted!==false?'predicted':state.actual!==false?'actual':null):null;
          const rows=(powerKey?d.power.filter(r=>r[powerKey]):d.points).filter(r=>r.start>=d.start&&r.start<d.end);
          const step=Math.max(1,Math.ceil(rows.length/5));
          rows.filter((_,i)=>i%step===0).forEach(row=>{
            const value=powerKey?row[powerKey].kw:kind==='indoor'?(state.c1!==false?row.c1:state.c2!==false?row.c2:null):state.price!==false?row.price:null;
            if(!Number.isFinite(value))return;
            const time=powerKey?row[powerKey].start:row.start,y=powerKey?d.powerY(value):d.labelY(row);
            const text=document.createElementNS('http://www.w3.org/2000/svg','text');text.dataset.pointLabel='';text.setAttribute('x',d.left+(time-d.start)/(d.end-d.start)*(d.width-d.left-d.right));text.setAttribute('y',Math.max(d.top+10,Math.min(d.height-d.bottom-4,y-6)));text.textContent=round(value,2);svg.append(text);
          });
        }
        if(state.selected!=null)this.inspectChart(kind,state.selected);
      }
      if(!this._chartGesturesBound){
        this._chartGesturesBound=true;
        this.addEventListener('pointermove',e=>{
          const g=this._gesture;if(!g||!g.points.has(e.pointerId))return;
          g.points.set(e.pointerId,e.clientX);
          const span=g.bounds[1]-g.bounds[0],center=(g.bounds[0]+g.bounds[1])/2;
          if(g.pinch&&g.points.size===2){e.preventDefault();const distance=Math.abs([...g.points.values()][1]-[...g.points.values()][0]);if(distance>8&&g.distance>8)this.chartWindow(g.kind,span*g.distance/distance,center);}
          else if(!g.pinch&&Math.abs(e.clientX-g.start)>8&&Math.abs(e.clientX-g.start)>Math.abs(e.clientY-g.y)*1.4){this.chartWindow(g.kind,span,center-(e.clientX-g.start)/g.pixels*span);}
        });
        for(const type of ['pointerup','pointercancel','lostpointercapture'])this.addEventListener(type,e=>{this._gesture?.points.delete(e.pointerId);if(!this._gesture?.points.size)this._gesture=null;});
      }
    }
    pricePowerChart(){
      const now=Date.now(),[start,end]=this.chartBounds('price',now-43200000,now+43200000),quarter=900000,data=this.electricityData();
      const firstHour=Math.floor(start/HOUR_MS)*HOUR_MS,lastHour=Math.ceil(end/HOUR_MS)*HOUR_MS;
      const {forecast}=this.forecastAttributes();
      const scheduleActive=this.planIsActive(forecast);
      const rows=new Map((data?.history||[]).map(r=>[r.start*1000,{...r,start:r.start*1000,end:r.end*1000}]));
      const live=new Map();
      const inline=backendControl(this._hass?.states).inline?.[1]?.state==='on'&&forecast?.inline_plan?.power_steps;
      const planned=(this.config.demo?this._plan?.steps:scheduleActive?(inline?.length?inline:forecast?.steps):[])||[];
      for(const step of planned){
        if(!['start','end','compressor_kw','inline_kw','price'].every(k=>Number.isFinite(step[k])))continue;
        const from=Math.max(now,chartTimestamp(step.start)),until=chartTimestamp(step.end);
        if(until<=from)continue;
        // A price quarter can contain multiple commands or ventilation intervals.
        for(let t=Math.floor(Math.max(firstHour,from)/quarter)*quarter;t<Math.min(lastHour,until);t+=quarter){
          const a=Math.max(t,from),b=Math.min(t+quarter,until),duration=b-a;
          if(duration<=0)continue;
          const row=live.get(t)||{price:step.price,start:a,end:b,duration:0,power:0,inline:0,activity:[]};
          const activity=chartActivity(step.activity,a,b)??chartActivity([step],a,b);
          row.activity.push(...activity);
          row.start=Math.min(row.start,a);
          row.end=Math.max(row.end,b);
          row.duration+=duration;
          row.power+=(step.compressor_kw+step.inline_kw+(step.ventilation_fan_kw??0))*duration;
          row.inline+=step.inline_kw*duration;
          live.set(t,row);
        }
      }
      for(const [t,latest] of live)rows.set(t,{start:t,end:t+quarter,...rows.get(t),price:latest.price});
      for(const p of this._market?.prices||[]){for(let t=Math.floor(Math.max(p.start,start)/quarter)*quarter;t<Math.min(p.end,end);t+=quarter){if(t<p.start)continue;const row=rows.get(t)||{start:t,end:t+quarter};row.price=p.price;rows.set(t,row);}}
      const points=[];
      for(let t=firstHour;t<lastHour;t+=quarter){
        const row=rows.get(t)||{start:t,end:t+quarter};
        const archived=Number.isFinite(row.predicted_kw)?chartActivity(row.activity,row.start,row.end):null;
        if(archived?.length)row.powerInterval={start:archived[0].start,end:archived.at(-1).end,
          duration:archived.reduce((sum,part)=>sum+part.end-part.start,0)};
        if(row.end>now){
          row.inactive=!scheduleActive;
          row.spaceHeatingOff=forecast?.space_heating_enabled===false;
          row.inline_estimate=scheduleActive?forecast?.inline_plan?.activity:null;
          if(scheduleActive){
            const current=live.get(t);
            const past=t<now?(chartActivity(row.activity,t,now)??chartActivity([row],t,now)):[];
            row.activity=[...past,...(current?.activity||[])];
            if(t>=now||row.predicted_kw==null){
              row.predicted_kw=current?current.power/current.duration:null;
              if(current)row.powerInterval={start:current.start,end:current.end,duration:current.duration};
            }
            row.inline_kw=current?current.inline/current.duration:null;
          }else row.inline_kw=null;
        }
        points.push(row);
      }
      const width=Math.max(320,Math.min(760,(this._width||this.clientWidth)-80)),height=220,left=38,right=38,top=24,bottom=32;
      const state=this.chartState('price'),power=hourlyPower(points,now);
      const pv=state.price===false?[]:points.filter(r=>r.end>start&&r.start<end).map(r=>r.price).filter(Number.isFinite);
      const lo=Math.min(0,...pv),hi=Math.max(1,...pv);
      const powerMax=Math.max(1,...power.flatMap(hour=>['predicted','actual']
        .filter(key=>state[key]!==false&&hour[key]?.end>start&&hour[key]?.start<end).map(key=>hour[key].kw)));
      const x=t=>left+(t-start)/(end-start)*(width-left-right),y=v=>height-bottom-(v-lo)/(hi-lo)*(height-top-bottom),yp=v=>height-bottom-v/powerMax*(height-top-bottom),tz=data?.timezone||this._hass?.config?.time_zone||'Europe/Stockholm';
      const bars=points.filter(r=>r.end>start&&r.start<end&&Number.isFinite(r.price)).map(r=>{
        const inactive=r.inactive,a=Math.max(start,r.start),b=Math.min(end,r.end);
        const left=x(a),barWidth=Math.max(.5,x(b)-left-1),segments=chartActivity(r.activity,a,b);
        const colour=(action,inline)=>inactive?'#e1e9ed':inline>0&&state.inline!==false?'#d59a58':state.schedule===false?'#e1e9ed':action==='heat'?'#a3c7b7':action==='dhw'?'#b0c7df':'#e1e9ed';
        const rect=(from,to,action,inline,precise,estimated=false)=>`<rect data-schedule="${inactive?'inactive':'forecast'}" data-start="${r.start}" ${estimated?`data-inline-estimate data-inline-seconds="${(to-from)/1000}"`: ''} ${precise?`data-activity="${action}" data-activity-seconds="${(to-from)/1000}"`:''} ${inline>0?`data-inline-kw="${inline}"`:''} x="${left+(from-a)/(b-a)*barWidth}" y="${Math.min(y(0),y(r.price))}" width="${(to-from)/(b-a)*barWidth}" height="${Math.max(1,Math.abs(y(r.price)-y(0)))}" fill="${colour(action,inline)}"><title>${clock(from,tz)} · ${round(r.price,3)} SEK/kWh${precise?` · ${action==='dhw'?'DHW':action==='heat'?'Heating':'Coast'} ${round((to-from)/60e3,2)} min`:estimated?` · ${round((to-from)/60e3,2)} min`:' · Quarter-hour estimate'}${inline>0?` · Inline estimate ${round(inline,2)} kW`:''}</title></rect>`;
        const schedule=segments===null?rect(a,b,r.action,r.inline_kw,false)
          :rect(a,b,'off',0,false)+(inactive?'':segments.filter(s=>s.action!=='off'||s.inline_kw>0).map(s=>rect(s.start,s.end,s.action,s.inline_kw,true)).join(''));
        const estimates=state.inline===false?[]:chartActivity(r.inline_estimate,a,b)||[];
        return schedule+estimates.filter(s=>s.inline_kw>0).map(s=>rect(s.start,s.end,s.action,s.inline_kw,false,true)).join('');
      }).join('');
      const path=key=>{
        let d='',previousEnd=null;
        for(const hour of power){
          const average=hour[key];
          if(!average)continue;
          const from=Math.max(start,average.start),until=Math.min(end,average.end);
          if(until<=from)continue;
          const level=yp(average.kw);
          d+=(from===previousEnd?`V${level}`:`M${x(from)} ${level}`)+` H${x(until)} `;
          previousEnd=until;
        }
        return d;
      };
      return this.chartShell('price','Prices & schedule',`<svg viewBox="0 0 ${width} ${height}" role="img" aria-label="Electricity prices and hourly average power"><text x="0" y="12">SEK/kWh</text><text x="${width}" y="12" text-anchor="end">kW · hourly avg</text>${bars}<path data-series="predicted" d="${path('predicted')}" stroke="${scheduleActive?'#527eb5':'#8799a4'}" ${scheduleActive?'':'stroke-dasharray="4 4"'} stroke-width="2.4" fill="none"/><path data-series="actual" d="${path('actual')}" stroke="#b6673b" stroke-width="2.4" fill="none"/><line x1="${x(now)}" x2="${x(now)}" y1="${top}" y2="${height-bottom}" stroke="#647b89" stroke-dasharray="3 4"/><text x="${x(now)+4}" y="${top+10}">Now</text><text x="0" y="${top+8}">${round(hi,2)}</text><text x="0" y="${height-bottom}">${round(lo,2)}</text><text x="${width}" y="${top+8}" text-anchor="end">${round(powerMax,1)}</text>${Array.from({length:5},(_,i)=>start+(end-start)*i/4).map(t=>`<text x="${x(t)}" y="${height-5}" text-anchor="${t===start?'start':t===end?'end':'middle'}">${clock(t,tz)}</text>`).join('')}</svg>${!scheduleActive?'<p data-plan-inactive>Future schedule inactive · archived predictions are shown for comparison.</p>':''}`,{points,power,start,end,width,left,right,top,bottom,height,tz,labelY:r=>y(r.price),powerY:yp});
    }
    async refreshIndoorHistory(force=false){
      if(!this._hass?.callApi||this.config?.demo||this._indoorBusy||(!force&&this._indoorFetched&&Date.now()-this._indoorFetched<300000))return;
      this._indoorBusy=true;const now=Date.now();
      try{
        const ids=['sensor.ovanvaning_temperature','sensor.nedervaning_temperature'];
        const rows=await this._hass.callApi('GET',`history/period/${new Date(now-43200000).toISOString()}?filter_entity_id=${ids.join(',')}&end_time=${encodeURIComponent(new Date(now).toISOString())}&minimal_response`);
        const history={};
        for(const group of rows){if(!group.length)continue;const id=group[0].entity_id;if(!ids.includes(id))continue;
          let attrs={...(this._hass.states[id]?.attributes||{}),...(group[0].attributes||{})};
          history[id]=group.map(r=>{if(r.attributes)attrs={...attrs,...r.attributes};return {time:Date.parse(r.last_updated||r.last_changed),value:temperature({state:r.state,attributes:attrs})};}).filter(r=>Number.isFinite(r.time)).sort((a,b)=>a.time-b.time);
        }
        this._indoorHistory=history;this._indoorHistoryError='';
      }catch{this._indoorHistory={};this._indoorHistoryError='Recorded temperatures unavailable';}
      finally{this._indoorFetched=now;this._indoorBusy=false;this.render();}
    }
    indoorChart(){
      const now=Date.now(),[start,end]=this.chartBounds('indoor',now-43200000,now+43200000),state=this.chartState('indoor');
      const ids=['sensor.ovanvaning_temperature','sensor.nedervaning_temperature'];
      const forecast=Object.values(this._hass?.states||{}).find(s=>s.attributes?.controller_domain==='nibe_f750'&&s.attributes?.forecast)?.attributes.forecast;
      const active=this.planIsActive(forecast),rows=this.config.demo?this._plan?.steps:active&&forecast?.space_heating_enabled!==false?forecast?.steps:[];
      const times=new Set([now]);for(const id of ids)for(const r of this._indoorHistory?.[id]||[])if(r.time<=now)times.add(Math.max(now-43200000,r.time));
      for(const r of rows||[]){const t=r.end*(this.config.demo?1:1000);if(t>now&&t<=now+43200000)times.add(t);}
      const points=[...times].sort((a,b)=>a-b).map((time,i,all)=>{
        const point={start:time,end:all[i+1]||time+1,predicted:time>now};
        ids.forEach((id,n)=>{
          if(time<now){const readings=this._indoorHistory?.[id]||[];const r=readings.filter(v=>v.time<=time).at(-1);point[`c${n+1}`]=r?.value??null;}
          else if(time===now)point[`c${n+1}`]=this.config.demo?this._initial?.temps?.[n]:temperature(this._hass?.states?.[id]);
          else {const r=(rows||[]).find(v=>v.end*(this.config.demo?1:1000)===time);point[`c${n+1}`]=this.config.demo?r?.temps?.[n]:r?.[`room${n+1}`]??null;}
        });return point;
      });
      const width=Math.max(320,Math.min(760,(this._width||this.clientWidth)-80)),height=210,left=38,right=12,top=24,bottom=32;
      const values=points.filter(r=>r.end>start&&r.start<=end).flatMap(r=>[state.c1!==false?r.c1:null,state.c2!==false?r.c2:null]).filter(Number.isFinite);
      const lo=values.length?Math.floor((Math.min(...values)-.2)*2)/2:18,hi=values.length?Math.max(lo+1,Math.ceil((Math.max(...values)+.2)*2)/2):22;
      const x=t=>left+(t-start)/(end-start)*(width-left-right),y=v=>height-bottom-(v-lo)/(hi-lo)*(height-top-bottom);
      const path=(key,predicted)=>{if(predicted&&(!active||!points.some(r=>r.start>now&&Number.isFinite(r[key]))))return '';let d='',open=false;for(const r of points){if((predicted?r.start<now:r.start>now)){open=false;continue;}if(!Number.isFinite(r[key])){if(open&&!predicted)d+=`H${x(r.start)} `;open=false;continue;}const px=x(r.start),py=y(r[key]);d+=open?(predicted?`L${px} ${py} `:`H${px} V${py} `):`M${px} ${py} `;open=true;}return d;};
      const lines=['c1','c2'].map((key,i)=>`<path data-series="${key}" data-temperature="observed" d="${path(key,false)}" stroke="${i?'#cf8053':'#527eb5'}" fill="none" stroke-width="2.4"/><path data-series="${key}" data-temperature="predicted" d="${path(key,true)}" stroke="${i?'#cf8053':'#527eb5'}" fill="none" stroke-width="2.4" stroke-dasharray="6 4"/>`).join('');
      const tz=this._hass?.config?.time_zone||'Europe/Stockholm';
      const chart=this.chartShell('indoor','Indoor temperature',`<svg viewBox="0 0 ${width} ${height}" role="img" aria-label="C1 and C2 indoor temperatures, recorded and predicted"><text x="0" y="12">°C</text>${lines}<line x1="${x(now)}" x2="${x(now)}" y1="${top}" y2="${height-bottom}" stroke="#647b89" stroke-dasharray="3 4"/><text x="${x(now)+4}" y="${top+10}">Now</text><text x="0" y="${top+8}">${round(hi,1)}</text><text x="0" y="${height-bottom}">${round(lo,1)}</text>${Array.from({length:5},(_,i)=>start+(end-start)*i/4).map((t,i)=>`<text x="${x(t)}" y="${height-5}" text-anchor="${i===0?'start':i===4?'end':'middle'}">${clock(t,tz)}</text>`).join('')}</svg>`,{points,start,end,width,left,right,top,bottom,height,tz,labelY:r=>y(state.c1!==false?r.c1:r.c2)});
      return `<section class="plot indoor-temperatures">${chart}<div class="legend"><span><i style="background:#527eb5"></i>C1 · Upstairs</span><span><i style="background:#cf8053"></i>C2 · Downstairs</span></div>${!this.config.demo&&!active?'<p>No active plan prediction</p>':''}${this._indoorHistoryError?`<p>${this._indoorHistoryError}</p>`:''}</section>`;
    }
    weatherChart(){
      const prediction=this.forecastAttributes().forecast;
      const suggested=!this.config.demo&&prediction?.steps?.filter(s=>Number.isFinite(s.start)&&Number.isFinite(s.outdoor)).map(s=>({
        ...s,start:s.start*1000,end:s.end*1000,sampleTime:Number.isFinite(s.outdoor_at)?s.outdoor_at*1000:undefined,
      }));
      const rows=suggested?.length?suggested:this._slots||[];if(!rows.length)return '<h2>Outdoor forecast</h2><p>No continuous forecast interval is available.</p>';
      const tz=this._market?.tz||this._hass?.config?.time_zone||'Europe/Stockholm';
      const [start,end]=this.chartBounds('weather',rows[0].start,rows.at(-1).end);
      const samples=[];
      for(const row of rows){
        if(!Number.isFinite(row.outdoor))continue;
        const sampleTime=row.sampleTime??(row.start+row.end)/2;
        const previous=samples.at(-1);
        // A ventilation change can split an interval while keeping its weather sample.
        if(previous?.sampleTime===sampleTime)previous.end=row.end;
        else samples.push({...row,sampleTime});
      }
      const points=samples.filter(r=>r.end>start&&r.start<end);
      if(!points.length)return '<h2>Outdoor forecast</h2><p>No forecast data in this interval.</p>';
      const temperatureAt=time=>{
        const index=samples.findIndex(point=>point.sampleTime>=time);
        if(index===-1)return samples.at(-1).outdoor;
        if(index===0)return samples[0].outdoor;
        const before=samples[index-1],after=samples[index];
        return before.outdoor+(after.outdoor-before.outdoor)*(time-before.sampleTime)/(after.sampleTime-before.sampleTime);
      };
      const visible=[{sampleTime:start,outdoor:temperatureAt(start)},
        ...samples.filter(point=>point.sampleTime>start&&point.sampleTime<end),
        {sampleTime:end,outdoor:temperatureAt(end)}];
      const width=Math.max(320,Math.min(760,(this._width||this.clientWidth)-80)),height=180,left=38,right=12,top=24,bottom=32;
      const values=visible.map(p=>p.outdoor);
      const lo=Math.min(...values,0),hi=Math.max(...values,lo+1);
      const x=t=>left+(t-start)/(end-start)*(width-left-right),y=v=>height-bottom-(v-lo)/(hi-lo)*(height-top-bottom);
      const path=visible.map((r,i)=>`${i?'L':'M'}${x(r.sampleTime)} ${y(r.outdoor)}`).join(' ');
      return this.chartShell('weather','Outdoor forecast',`<svg viewBox="0 0 ${width} ${height}" role="img" aria-label="Outdoor temperature forecast"><text x="0" y="12">°C</text><path data-series="temperature" d="${path}" fill="none" stroke="#527eb5" stroke-width="2.5"/><text x="0" y="${top+8}">${round(hi,2)}</text><text x="0" y="${height-bottom}">${round(lo,2)}</text>${Array.from({length:4},(_,i)=>start+(end-start)*i/3).map((t,i)=>`<text x="${x(t)}" y="${height-5}" text-anchor="${i===3?'end':i===0?'start':'middle'}">${clock(t,tz)}</text>`).join('')}</svg>`,{points,start,end,width,left,right,top,bottom,height,tz});
    }

    forecastAttributes(){
      return Object.values(this._hass?.states||{}).find(s=>s.attributes?.controller_domain==='nibe_f750'&&s.attributes?.forecast)?.attributes||{};
    }

    planJournal(entries){
      if(this.config.demo||!Array.isArray(entries)||!entries.length)return '';
      const [current]=entries;
      const tz=this._hass?.config?.time_zone||this._market?.tz||'Europe/Stockholm';
      const timestamp=escapeHTML(when(current.time*1000,tz));
      return `<section class="plot plan-journal" aria-label="Plan journal">
        <div class="journal-heading">
          <div><h2>Plan journal</h2><div class="label">${timestamp} · ${current.narrated?'Local narration':'Built-in summary'}</div></div>
          <div class="journal-logo"><img src="${escapeHTML(journalLogo)}" width="1280" height="853" alt=""></div>
        </div>
        <p data-journal-summary>${escapeHTML(current.text)}</p>
      </section>`;
    }

    roomCards(steps){
      const zones=this.config.model?.zones||[{name:'Upstairs'},{name:'Downstairs'}];
      const sensors=['sensor.ovanvaning_temperature','sensor.nedervaning_temperature'];
      return zones.map((zone,i)=>{
        const room=this.config.demo?this._initial?.temps?.[i]:temperature(this._hass?.states?.[zone.temperature_entity||sensors[i]]);
        const offset=this._hass?.states?.[`number.vp_heating_offset_climate_system_${i+1}`]?.state??this._telemetry?.offsets?.[i];
        return `<div class="fact zone">
          <div class="label">${escapeHTML(zone.name||`Climate ${i+1}`)}</div>
          <strong class="value">${round(room)} °C</strong>
          ${zone.min_c!==undefined?`<div class="label">${round(zone.min_c)}–${round(zone.max_c)} °C model bounds</div>`:''}
          ${steps.length?`<div class="label">Predicted ${round(Math.min(...steps.map(s=>s.temps[i])))}–${round(Math.max(...steps.map(s=>s.temps[i])))} °C</div>`:''}
          ${offset!=null||this._telemetry?`<div class="label">Offset ${escapeHTML(offset??'—')}</div>`:''}
        </div>`;
      }).join('');
    }

    costCard(){
      const daily=this.electricityData()?.daily,now=Date.now()/1000;
      const costs=daily?.start<=now&&now<daily?.end?daily:{};
      const formatter=new Intl.NumberFormat(undefined,{minimumFractionDigits:2,maximumFractionDigits:2});
      const energy=new Intl.NumberFormat(undefined,{minimumFractionDigits:1,maximumFractionDigits:1});
      const amount=(value,partial,kwh)=>{
        if(!Number.isFinite(value))return '—';
        const note=partial?'Partial':Number.isFinite(kwh)?energy.format(kwh)+' kWh':'';
        return `${formatter.format(value)} kr${note?`<small>${note}</small>`:''}`;
      };
      const timing=costs.comparison?.basis==='timing only';
      const comparison=costs.comparison;
      const signed=v=>(v>=.005?'+':'')+formatter.format(Math.abs(v)<.005?0:v)+' kr';
      const breakdown=[costs.default_raw_sek,comparison?.volume_sek,comparison?.reserve_sek].every(Number.isFinite)
        ?`<details class="cost-details"${this._costDetailsOpen?' open':''}><summary>Cost details</summary>
          <strong>Smart Control</strong>
          ${Number.isFinite(costs.recorded_sek)?`<span>So far ${formatter.format(costs.recorded_sek)} kr</span>`:''}
          ${Number.isFinite(costs.projected_sek)?`<span>Remaining ${formatter.format(costs.projected_sek)} kr</span>`:''}
          <strong>Default</strong>
          <span>Fixed curve ${formatter.format(costs.default_raw_sek)} kr</span>
          <span>Heat quantity ${signed(comparison.volume_sek)}</span>
          <span>Midnight reserve ${signed(comparison.reserve_sek)}</span>
          Both include the fan.</details>`:'';
      const defaultNote=Number.isFinite(costs.default_sek)
        ?(timing?'Timing only':''):costs.comparison_reason;
      const defaultBasis=timing?'Same heating electricity use at the fixed curve’s average rate, plus fan electricity.'
        :'Estimated cost of equivalent heating and hot water using the fixed F750 curve and Normal hot water.';
      return `<div class="fact cost-fact">
        <div class="label">Estimated cost today</div>
        <dl><div title="Compressor, inline heater and fan estimates so far plus the remaining plan"><dt>Smart Control</dt><dd>${amount(costs.smart_sek,costs.smart_partial,costs.smart_kwh)}</dd></div>
        <div title="${defaultBasis}"><dt>Default</dt><dd>${amount(costs.default_sek,costs.default_partial,costs.default_kwh)}${defaultNote?`<small>${escapeHTML(defaultNote)}</small>`:''}</dd></div></dl>
        ${breakdown}
      </div>`;
    }

    render(){
      if(!this.config)return;
      const backend=backendControl(this._hass?.states),controller=!this.config.demo&&backend.state,active=controller?.state==='on';
      const inlineHeater=controller&&backend.inline,heating=controller&&backend.heating;
      const cap=controller?.attributes?.control?.inline_heat;
      const capWarning=cap?.restore_pending
        ? (cap.cap_available===false?'Inline heater limit unavailable. The F750 may still allow extra heat.'
                                   :'Waiting for the F750 to confirm the 0 kW inline heater limit.')
        : '';
      const settings=settingToggle('inline-heater','Inline heater',inlineHeater,'Allowed','Blocked')
        +settingToggle('space-heating','Space heating',heating,'On','Off');
      const {plan_journal}=this.forecastAttributes();
      const market=this._market,steps=this._plan?.steps||[],model=this.config.model;
      const backendState=backend.status;
      const status=!controller?'Not running':!['on','off'].includes(controller.state)?'Controller unavailable':!active?'Paused':backendState&&!['unknown','unavailable'].includes(backendState)?backendState:'Backend update required';
      const groups=[];for(const s of steps){const p=groups.at(-1);if(p&&p.action===s.action&&p.hz===s.hz&&p.inline_kw===s.inline_kw)p.end=s.end;else groups.push({...s});}
      this.shadowRoot.innerHTML=`<style>${style}</style><ha-card><header><div><div class="eyebrow">NIBE / SMART CONTROL</div><h1>Heat ahead</h1></div><span class="badge">${this.config.demo?'Demo · planning preview':escapeHTML(status)}</span></header><div class="body">${this._error?`<div class="error">${escapeHTML(this._error)}</div>`:''}<div class="facts">
        ${capWarning?`<p class="error" role="status">${capWarning}</p>`:''}
        ${this.costCard()}
        ${this.roomCards(steps)}</div>
        ${this.planJournal(plan_journal)}
        <div class="plots"><section class="plot">${this.pricePowerChart()}</section>${this.indoorChart()}<section class="plot">${this.weatherChart()}</section></div>
        ${steps.length?`<p class="water-reserve">Hot water ${round(this._initial?.water)} °C · lowest modeled ${round(Math.min(...steps.map(s=>s.water)))} °C · model minimum ${round(model.dhw.min_c)} °C</p>`:''}${steps.length?`<details><summary>Schedule · ${groups.length} blocks</summary><table class="schedule"><thead><tr><th>From</th><th>Until</th><th>Action</th><th>Inline</th></tr></thead><tbody>${groups.map(g=>`<tr><td>${clock(g.start,market.tz)}</td><td>${clock(g.end,market.tz)}</td><td>${g.action==='off'?'Coast':g.action==='dhw'?'DHW':'Heat'}${g.hz?` · ${g.hz} Hz`:''}</td><td>${g.inline_kw?`${g.inline_kw} kW`:'—'}</td></tr>`).join('')}</tbody></table></details>`:''}${!this.config.demo&&!controller?'<p>Install the NIBE F750 integration through HACS, then add it under Devices & services.</p>':''}<div class="controls">${controller?`<button id="control">${active?'Pause control':'Resume control'}</button>`:''}${settings}<button id="refresh" ${this._busy?'disabled':''}>Refresh</button></div></div></ha-card>`;
      this.bindCharts();
      this.shadowRoot.getElementById('control')?.addEventListener('click',async()=>{try{await this._hass.callService(backend.id.split('.')[0],active?'turn_off':'turn_on',{entity_id:backend.id});}catch(e){this._error=e.message;this.render();}});
      const details=this.shadowRoot.querySelector('.cost-details');
      details?.addEventListener('toggle',()=>{this._costDetailsOpen=details.open;});
      for(const [id,entity] of [['inline-heater',inlineHeater],['space-heating',heating]]) this.shadowRoot.getElementById(id)?.addEventListener('click',async()=>{
        try{await this._hass.callService('switch',entity[1].state==='on'?'turn_off':'turn_on',{entity_id:entity[0]});}
        catch(e){this._error=e.message;this.render();}
      });
      this.shadowRoot.getElementById('refresh')?.addEventListener('click',()=>{this.refresh(true);this.refreshIndoorHistory(true);});
      this.shadowRoot.querySelectorAll('[data-source]').forEach(e=>e.addEventListener('change',()=>{this[`_${e.dataset.source}`]=e.value;this.refresh(true);}));
    }
  }
  customElements.define('nibe-f750-smart-card',F750SmartCard);
  window.customCards=window.customCards||[];window.customCards.push({type:'nibe-f750-smart-card',name:'NIBE Smart Control',description:'Price/weather planning and optional HA control for F750 heating.'});
}
