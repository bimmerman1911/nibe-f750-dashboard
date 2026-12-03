/* NIBE F750 Dashboard — MIT license. Uses Home Assistant's built-in myUplink entities. */
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const EXHAUST_FAN_ENTITY = 'sensor.vp_exhaust_air_fan_speed';
const readings = {
  outdoor: ['Outdoor', '°C'], room: ['Indoor', '°C'], room_c1:['Indoor · C1','°C'], room_c2:['Indoor · C2','°C'],
  degree_minutes:['Degree minutes',''],system_status:['Status',''],heater_limit:['Maximum inline power','kW'], hot_water: ['Hot water', '°C'],
  supply: ['Heating supply', '°C'], return: ['Heating return', '°C'],
  exhaust_air: ['Extract air', '°C'], leaving_air: ['Discharge air', '°C'],
  evaporator: ['Evaporator', '°C'], condenser: ['Condenser', '°C'],
  compressor_frequency: ['Compressor', 'Hz'], heater_power: ['Auxiliary heater', 'kW'],
  electrical_power: ['Electrical input', 'kW'], cop: ['COP', ''], electricity_price: ['Electricity price', ''],
  operation: ['Operating mode', ''], compressor_status: ['Compressor status', ''], shower_minutes: ['Shower time', 'min'],
  condenser_water_out: ['Condenser water outlet', '°C'], air_flow: ['Extract airflow', ''],
  reference_air_flow: ['Reference airflow', ''], pump_speed: ['GP1 speed', '%'], fan_speed: ['Exhaust fan speed', '%'],
  hot_water_charge: ['Hot water control', '°C'], hot_gas: ['Hot gas', '°C'], suction: ['Suction gas', '°C'],
  heating_supply: ['Heating supply after buffer', '°C'], heating_return: ['Heating return after buffer', '°C'], heater_out: ['Water after immersion heater', '°C'],
};
// F750 parameter IDs; myUplink unique IDs are `${device_id}-${parameter_id}`.
// References and compatibility notes: docs/discovery.md.
const points = {degree_minutes:[],system_status:[],heater_limit:[],pump_speed:[],fan_speed:[],outdoor:['40004'],room:['40033'],hot_water:['40013'],supply:['40008'],return:['40012'],exhaust_air:['40025'],leaving_air:['40026'],evaporator:['40020'],condenser:['40019'],compressor_frequency:['43136'],heater_power:['43084'],operation:['49994'],compressor_status:['43427','43435'],shower_minutes:[],condenser_water_out:['40017'],air_flow:['40050'],reference_air_flow:['43124'],hot_water_charge:['40014'],hot_gas:['40018'],suction:['40022'],heating_supply:['40047'],heating_return:['40048'],heater_out:[]};
// API names can vary from the older F-series register catalog. Match only
// explicit measurement names/BT designations, scoped to the selected device.
const aliases = {
  degree_minutes:[/(?:^| )degree minutes(?: [0-9]+)?$/],
  system_status:[/^(?:vp )?status$/],
  heater_limit:[/(?:^| )(?:set )?max(?:imum)? (?:electrical add|electrical addition|inline heater power)$/],
  pump_speed: [/(?:^| )speed heating medium pump 1$/, /(?:^| )heating medium pump (?:1 |gp1 )?speed$/, /(?:^| )gp1 speed$/],
  fan_speed: [/(?:^| )exhaust air fan speed$/, /(?:^| )fan speed exhaust air$/, /(?:^| )gq2 (?:fan )?speed$/],
  outdoor: [/(?:^| )outdoor temperature(?: bt1)?$/, /(?:^| )bt1(?: outdoor temperature)?$/],
  room: [/(?:^| )(?:room|indoor) temperature(?: bt50)?$/, /(?:^| )bt50(?: room temp(?:erature)?(?: s1)?)?$/],
  hot_water: [/(?:^| )hot water (?:top|temperature top)(?: bt7)?$/, /(?:^| )bt7(?: hw top)?$/],
  supply: [/(?:^| )(?:supply|flow) (?:line )?temp(?:erature)?(?: (?:s1|bt2))?$/, /(?:^| )bt2(?: supply temp(?:erature)? s1)?$/],
  return: [/(?:^| )return (?:line )?temp(?:erature)?(?: bt3)?$/, /(?:^| )bt3(?: return temp(?:erature)?)?$/],
  exhaust_air: [/(?:^| )(?:exhaust|extract) air (?:temp(?:erature)?)(?: (?:1|bt20))?$/, /(?:^| )bt20$/],
  leaving_air: [/(?:^| )(?:vented|discharge|leaving) air temp(?:erature)?(?: (?:1|bt21))?$/, /(?:^| )bt21$/],
  evaporator: [/(?:^| )evaporator temp(?:erature)?(?: bt16)?$/, /(?:^| )bt16$/],
  condenser: [/(?:^| )liquid line(?: temp(?:erature)?)?(?: bt15)?$/, /(?:^| )bt15$/],
  compressor_frequency: [/(?:^| )(?:current|actual) compressor frequency$/, /(?:^| )compressor frequency(?: actual)?$/],
  heater_power: [/(?:^| )(?:internal )?(?:electrical addition|auxiliary heater|additional heater) power$/, /(?:^| )int el add power$/],
  operation: [/(?:^| )(?:current priority|priority|operating mode)$/],
  compressor_status: [/(?:^| )(?:current )?(?:compressor status|status compressor|compressor state)(?: ep14)?$/],
  shower_minutes: [/(?:^| )(?:available |remaining |estimated )?(?:shower|showering) (?:minutes|time|duration)(?: remaining|available)?$/],
  condenser_water_out: [/(?:^| )bt12 (?:condensor|condenser) out$/, /(?:^| )(?:condenser|condensor) (?:out|outlet|water outlet|outlet temperature)(?: bt12)?$/],
  air_flow: [/(?:^| )bs1 air flow$/, /(?:^| )(?:extract|exhaust) air ?flow$/],
  reference_air_flow: [/(?:^| )reference air speed sensor$/, /(?:^| )reference air ?flow$/, /(?:^| )air ?flow (?:ref|reference)$/],
  hot_water_charge: [/(?:^| )hot water (?:charging|control)(?: bt6)?$/, /(?:^| )bt6 hw load$/],
  hot_gas: [/(?:^| )(?:bt14 )?hot gas temp(?:erature)?(?: bt14)?$/],
  suction: [/(?:^| )(?:bt17 )?suction(?: gas)?(?: temp(?:erature)?)?(?: bt17)?$/],
  heating_supply: [/(?:^| )bt61 supply radiator temp$/, /(?:^| )(?:heating medium flow|supply temperature) after buffer(?: vessel)?(?: bt61)?$/, /(?:^| )bt61$/],
  heating_return: [/(?:^| )bt62 return radiator temp$/, /(?:^| )(?:heating medium return|return temperature) after buffer(?: vessel)?(?: bt62)?$/, /(?:^| )bt62$/],
  heater_out: [/(?:^| )bt63$/, /(?:^| )(?:heating medium supply|supply temperature) after (?:immersion|inline) heater(?: bt63)?$/],
};
const normalize = text => String(text || '').toLowerCase().replace(/[\u00ad]/g,'').replace(/[^a-z0-9]+/g,' ').trim();
export function discoverEntities(registry, deviceId, states = {}) {
  const rows = registry.filter(e => e.platform === 'myuplink' && e.device_id === deviceId && !e.disabled_by);
  const find = (ids, domains) => {
    for (const id of ids) {
      const matches = rows.filter(e => domains.includes(e.entity_id.split('.')[0]) && String(e.unique_id).endsWith(`-${id}`));
      if(matches.length === 1) return matches[0].entity_id;
      if(matches.length > 1) return undefined;
    }
  };
  const entities = Object.fromEntries(Object.entries(points).map(([key,ids])=>{
    const byId = find(ids,key==='compressor_status'?['sensor','binary_sensor']:['sensor','number','select']);
    if(byId) return [key,byId];
    const matches = rows.filter(e=>e.entity_id.startsWith(key==='heater_limit'?'select.':'sensor.') && !/-raw$/.test(e.unique_id) &&
      !(key==='compressor_frequency' && [e.original_name,e.name,states[e.entity_id]?.attributes?.friendly_name,e.entity_id.slice(7)].some(name=>/\b(target|request|requested|min|max|minimum|maximum)\b/.test(normalize(name)))) &&
      [e.original_name,e.name,states[e.entity_id]?.attributes?.friendly_name,e.entity_id.slice(7)].some(name=>
        (aliases[key] || []).some(pattern=>pattern.test(normalize(name)))));
    return [key,matches.length===1 ? matches[0].entity_id : undefined];
  }).filter(([,id])=>id));
  for(const [key,id] of Object.entries({degree_minutes:'sensor.vp_degree_minutes_2',system_status:'sensor.vp_status',heater_limit:'select.vp_set_max_electrical_add',fan_speed:EXHAUST_FAN_ENTITY})) {
    if(rows.some(e=>e.entity_id===id))entities[key]=id;
  }
  return {entities};
}
// Owner-supplied empirical power model: f in Hz, BT12 in °C, result in kW.
// Condenser heat is derived independently from air-side Q + modeled P;
// Corrupt liquid-flow readings and reported compressor power are never used.
export function calculateHeat(states, entities, referenceHistory={}) {
  const read = (key,kind) => {
    const s=states[entities[key]];
    if(!s || String(s.state ?? '').trim()==='' || ['unknown','unavailable'].includes(s.state)) return null;
    const n=Number(s.state), unit=String(s.attributes?.unit_of_measurement || '').toLowerCase().replace(/\s/g,'').replace(/³/g,'3');
    if(!Number.isFinite(n)) return null;
    if(kind==='frequency') return unit==='hz'?n:null;
    if(kind==='temperature') return unit==='°c'?n:unit==='°f'?(n-32)*5/9:null;
    if(kind==='flow') return ['l/min','l/m'].includes(unit)?n/60000:unit==='l/s'?n/1000:unit==='m3/h'?n/3600:unit==='m3/s'?n:null;
    return null;
  };
  const f=read('compressor_frequency','frequency'),bt12=read('condenser_water_out','temperature');
  const coefficient=bt12===null?null:0.0161+0.000208*(bt12-45);
  const power=f!==null && f>=0 && coefficient!==null && coefficient>=0 ? f*coefficient : null;
  const compressor=Number.isFinite(power)?power:null;
  const extract=read('exhaust_air','temperature'),discharge=read('leaving_air','temperature');
  let reference=read('reference_air_flow','flow');
  const referenceId=entities.reference_air_flow;
  if(referenceId && reference!==null && reference>=0) referenceHistory[referenceId]=reference;
  else if(String(states[referenceId]?.state).trim().toLowerCase()==='unknown') {
    const previous=referenceHistory[referenceId];
    if(typeof previous==='number' && Number.isFinite(previous) && previous>=0) reference=previous;
  }
  const measured=read('air_flow','flow');
  const useReference=reference!==null && reference>=0;
  const air=useReference?reference:measured;
  const sensible=air!==null && air>=0 && extract!==null && discharge!==null && extract>=discharge ? 1.2*1.006*air*(extract-discharge) : null;
  const qEvaporator=Number.isFinite(sensible)?sensible:null;
  const sum=qEvaporator!==null && compressor!==null?qEvaporator+compressor:null;
  const qCondenser=Number.isFinite(sum)?sum:null;
  const cop=qCondenser!==null && compressor>0?qCondenser/compressor:null;
  return {cop,compressor,compressorMethod:compressor!==null?'frequency-bt12':null,qCondenser,qEvaporator,evaporatorMethod:qEvaporator!==null?(useReference?'reference-sensible':'sensible'):null};
}
export function calculateShowerTime(states,entities,options={}) {
  const number=key=>{
    const s=states[entities[key]],value=String(s?.state??'').trim();
    return s && value!=='' && Number.isFinite(Number(value)) ? {value:Number(value),unit:String(s.attributes?.unit_of_measurement||'').toLowerCase().trim()} : null;
  };
  const direct=number('shower_minutes');
  const factor=direct ? ({min:1,minutes:1,s:1/60,h:60})[direct.unit] : undefined;
  if(direct && factor!==undefined && direct.value>=0) return {minutes:direct.value*factor,estimated:false};
  const toC=s=>s?.unit==='°c'?s.value:s?.unit==='°f'?(s.value-32)*5/9:null;
  const top=toC(number('hot_water')),bottom=toC(number('hot_water_charge'));
  const {tank_volume_l:volume=180,cold_water_c:cold=10,shower_temperature_c:target=40,flow_l_min:flow=10}=options;
  if([top,bottom].some(v=>v===null) || ![volume,cold,target,flow].every(Number.isFinite) || volume<=0 || flow<=0 || target<=cold) return null;
  const minutes=top<target ? 0 : Math.max(0,volume*((top+bottom)/2-cold)/(target-cold)/flow);
  return Number.isFinite(minutes)?{minutes,estimated:true,volume,cold,target,flow}:null;
}
const css = `
:host{container-type:inline-size;display:block;color:#203344;color-scheme:light;font-family:var(--paper-font-body1_-_font-family,Inter,system-ui,sans-serif)}*{box-sizing:border-box}ha-card{display:block;background:#fff;color:#203344;border:1px solid #dce6eb;border-radius:20px;overflow:hidden}.body{padding:8px}.schematic{padding:4px}.scheme-scroll{overflow-x:auto;border-radius:12px}.scheme-scroll:focus-visible{outline:2px solid #268b73;outline-offset:2px}.portrait{display:none}svg{display:block;width:100%;min-width:820px;height:auto;margin:0}svg text{font-family:inherit;fill:#203344;font-size:12px}svg .muted{fill:#596d7d;font-size:11px}svg .node{fill:#fff;stroke:#b5c8d1;stroke-width:1.5}svg .pipe{fill:none;stroke-width:4;stroke-linecap:round;stroke-linejoin:round}svg .ref-high{stroke:#9171ba}svg .ref-low{stroke:#3d9c9a}svg .hot{stroke:#dd8051}svg .cold{stroke:#5a96bf}svg .pipe.air-in,svg .pipe.air-out{stroke-width:2;stroke-dasharray:5 5}svg .air-in{stroke:#dfa49c}svg .air-out{stroke:#9ac6e1}svg .sensor-dot{fill:#fff;stroke:#466779;stroke-width:1.5}svg .sensor-leader{fill:none;stroke:#a2b5bf;stroke-width:1}svg .sensor-code{font-size:10px;fill:#667c8c}svg .direction{fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}svg .direction.air-in{stroke:#c54d43}svg .direction.air-out{stroke:#3988c2}svg .ambient-house{fill:none;stroke:#b5c8d1;stroke-width:1.5}svg .demo-label{fill:#895a14;font-size:10px}svg .energy{font-size:15px;font-weight:700}svg .shower{font-size:14px;font-weight:600}svg .flow{stroke-dasharray:3 14;stroke:#ffffffbb;stroke-width:2;animation:flow 3s linear infinite}svg .flow.air-in{stroke:#c54d43}svg .flow.air-out{stroke:#3988c2}svg .flow.paused{animation:none;opacity:0}@keyframes flow{to{stroke-dashoffset:-68}}.setup{padding:12px;color:#596d7d;font-size:12px}.setup p{line-height:1.5}.setup label{display:block;margin-bottom:8px}.setup button,.setup select{font:inherit;border:1px solid #cbdcde;border-radius:10px;background:#fff;color:#203344;padding:10px;max-width:100%;min-height:44px}.setup select{width:100%}.setup button{margin-top:8px;cursor:pointer}button:focus-visible,select:focus-visible{outline:2px solid #268b73;outline-offset:3px}
@container(max-width:700px){.scheme-scroll{overflow:visible}.landscape{display:none}.portrait{display:block;min-width:0}.portrait text{font-size:14px}.portrait .muted{font-size:13px}.portrait .sensor-code{font-size:12px}.portrait .energy{font-size:16px}.portrait .demo-label{font-size:10px}.setup select{font-size:16px}}@media(prefers-reduced-motion:reduce){svg .flow{animation:none}}
`;
export class NibeF750Card extends HTMLElement {
  constructor() { super(); this.attachShadow({mode:'open'}); }
  setConfig(config) {
    if (!config) throw new Error('Card configuration is required.');
    this._manual = config.entities !== undefined;
    this._selectedDevice = config.device_id;
    this.config = {title:'F750', entities:{}, ...config};
    if (this._manual && !this.config.entities.fan_speed && Object.values(this.config.entities).some(id=>/^(sensor|number|select)\.vp_/.test(id))) {
      this.config.entities={...this.config.entities,fan_speed:EXHAUST_FAN_ENTITY};
    }
    this._discoveryMessage = this._manual ? '' : 'Discovering your myUplink heat pump…';
    this._discovered = false; this._discoveryFailed=false;
    this.render();
    this.discover();
  }
  set hass(hass) {
    this._hass = hass;
    this.discover();
    const ids = [...new Set([...Object.values(this.config?.entities || {}),'sensor.ovanvaning_temperature','sensor.nedervaning_temperature',...Object.keys(hass.states).filter(id=>id.startsWith('weather.'))])];
    const changed = !this._lastStates || ids.some(id => this._lastStates[id] !== hass.states[id]);
    this._lastStates = Object.fromEntries(ids.map(id => [id, hass.states[id]]));
    if (changed) this.render();
  }
  async discover(refresh = false) {
    if (!this.config || this._manual || !this._hass?.callWS || this._discovering || (this._discovered && !refresh)) return;
    this._discovering = true;
    const config = this.config;
    try {
      const [registry,devices] = await Promise.all([
        this._hass.callWS({type:'config/entity_registry/list'}),
        this._hass.callWS({type:'config/device_registry/list'}),
      ]);
      if(this.config !== config) return;
      const ids = new Set(registry.filter(e=>e.platform==='myuplink').map(e=>e.device_id));
      const candidates = devices.filter(d=>ids.has(d.id));
      this._devices = candidates;
      const weathers=registry.filter(e=>e.entity_id.startsWith('weather.')&&!e.disabled_by);
      const smhi=weathers.filter(e=>e.platform==='smhi');
      this._weather=smhi.length===1?smhi[0].entity_id:weathers.length===1?weathers[0].entity_id:null;
      const f750 = candidates.filter(d=>/f\s*750/i.test(`${d.model || ''} ${d.name || ''}`));
      const selected = this._selectedDevice || config.device_id || (f750.length===1 ? f750[0].id : candidates.length===1 ? candidates[0].id : null);
      const device = candidates.find(d=>d.id===selected);
      this._selectedDevice = device?.id;
      const found = device ? discoverEntities(registry,device.id,this._hass.states) : {entities:{}};
      this.config = {...config,entities:found.entities};
      this._discoveryFailed=false;
      this._discoveryMessage = !device ? (candidates.length ? 'Choose your heat pump below.' : 'No myUplink devices found. Set up the built-in myUplink integration, then retry.') : `${device.name_by_user || device.name || device.model || 'myUplink'} · ${Object.keys(found.entities).length} readings discovered. Missing readings may not be exposed or enabled.`;
      this._discovered = true;
    } catch {
      this._discoveryFailed=true;
      this._discoveryMessage = 'Discovery failed. Check your Home Assistant connection and registry access, then retry.';
      this._discovered = true;
    } finally {
      this._discovering = false;
      this.render();
    }
  }
  static getStubConfig() { return {type:'custom:nibe-f750-card'}; }
  getCardSize() {
    const measured=this.shadowRoot.querySelector('ha-card')?.getBoundingClientRect().height;
    if(measured>0)return Math.ceil(measured/50);
    const width=this.clientWidth||400,content=Math.max(0,width-26);
    return Math.ceil((26+(width<=700?content*1335/400:Math.max(820,content)*620/1160))/50);
  }
  getGridOptions() { return {columns:24, min_columns:6, rows:'auto'}; }
  state(key) {
    let id=this.config?.entities?.[key];
    if(!id&&key==='room_c1')id=!this._manual&&this._hass?.states['sensor.ovanvaning_temperature']?'sensor.ovanvaning_temperature':this.config?.entities?.room;
    if(!id&&key==='room_c2'&&!this._manual)id='sensor.nedervaning_temperature';
    return this._hass?.states[id];
  }
  weatherState() {
    const states=this._hass?.states||{};
    const backend=Object.values(states).find(s=>s.attributes?.controller_domain==='nibe_f750'&&s.attributes?.forecast)?.attributes?.forecast?.weather_entity;
    const candidates=Object.keys(states).filter(id=>id.startsWith('weather.'));
    return states[this.config?.weather_entity||backend||this._weather||(candidates.length===1?candidates[0]:null)];
  }
  heaterLimit() {
    const state=this.state('heater_limit');
    if(!this.available(state))return '—';
    const match=String(state.state).match(/^\s*(\d+(?:[.,]\d+)?)\s*(kw|w)?\s*$/i);
    if(!match)return '—';
    const n=Number(match[1].replace(',','.'))/((match[2]||state.attributes?.unit_of_measurement||'kW').toLowerCase()==='w'?1000:1);
    return `${new Intl.NumberFormat(undefined,{maximumFractionDigits:2}).format(n)} kW`;
  }
  weatherIcon() {
    const current=this.weatherState(),condition=this.available(current)?current.state:'unavailable';
    const sun='<circle cx="27" cy="33" r="7"/><path d="M27 20V23M27 43V46M14 33H17M37 33H40M18 24L20 26M34 40L36 42M18 42L20 40M34 26L36 24"/>';
    const cloud='<path d="M16 40C9 40 10 29 18 30C18 18 34 18 36 29C47 27 49 41 40 41H16Z" fill="#dcebf5"/>';
    let shape=cloud;
    if(condition==='sunny')shape=sun;
    else if(condition==='clear-night')shape='<path d="M35 21A13 13 0 1 0 39 43A14 14 0 0 1 35 21Z" fill="#dcebf5"/>';
    else if(condition==='partlycloudy')shape=sun+cloud;
    else if(['rainy','pouring','lightning-rainy'].includes(condition))shape=cloud+'<path d="M19 45L16 51M29 45L26 51M39 45L36 51"/>';
    if(['lightning','lightning-rainy'].includes(condition))shape=(condition==='lightning'?cloud:shape)+'<path d="M29 32L22 44H29L24 54L37 39H30L34 32Z" fill="#d8ac55" stroke="#b78a38"/>';
    if(['snowy','snowy-rainy'].includes(condition))shape=cloud+'<path d="M19 45V53M15 49H23M34 45V53M30 49H38"/>';
    if(condition==='fog')shape=cloud+'<path d="M12 45H43M16 50H39"/>';
    if(['windy','windy-variant'].includes(condition))shape='<path d="M12 29H34Q44 29 39 23Q35 19 32 24M12 35H40Q49 35 44 42Q40 46 37 41M15 42H28"/>';
    if(condition==='exceptional')shape='<path d="M27 20L43 48H11Z"/><path d="M27 29V38M27 42V44"/>';
    if(condition==='unavailable'||!['sunny','clear-night','partlycloudy','cloudy','rainy','pouring','lightning','lightning-rainy','snowy','snowy-rainy','fog','windy','windy-variant','exceptional'].includes(condition))shape=cloud+'<text x="27" y="36" text-anchor="middle" style="font-size:12px;stroke:none">?</text>';
    return `<g data-weather-condition="${esc(condition)}" role="img" aria-label="Weather: ${esc(condition.replaceAll('-',' '))}" fill="none" stroke="#719bb9" stroke-width="1.8" stroke-linecap="round">${shape}</g>`;
  }
  ambientDeck(portrait) {
    const house='<path d="M15 33L27 22L39 33V48H15Z" fill="none" stroke="#6d9b82" stroke-width="2"/>';
    const tile=(id,key,x,y,width,color,icon='',height=78)=>{
      const raw=this.value(key),status=key==='system_status';
      const full=String(this.state(key)?.state||'—');
      const text=status?esc(full.length>42?full.slice(0,39)+'…':full):raw;
      return `<g data-reading="${key}" ${['BT1','C1','C2'].includes(id)?`data-sensor="${id}"`:''} class="ambient-panel" transform="translate(${x} ${y})"><title>${esc(readings[key][0])} · ${esc(full)}</title><rect width="${width}" height="${height}" rx="14" fill="${color}"/>${icon}<text x="${icon?52:16}" y="${height===54?18:26}" class="muted">${readings[key][0]}</text><text x="${width-12}" y="${height===54?18:26}" text-anchor="end" class="sensor-code">${id}</text><text x="${icon?52:16}" y="${height===54?40:53}" style="font-size:${status?13:18}px;font-weight:600">${text} ${this.available(this.state(key))?this.unit(key):''}</text></g>`;
    };
    return tile('BT1','outdoor',8,-57,portrait?184:190,'#edf5fb',this.weatherIcon())+
      tile('C1','room_c1',portrait?208:214,-57,portrait?184:190,'#eef7f1',house)+
      tile('C2','room_c2',portrait?8:420,portrait?33:-57,portrait?184:190,'#eef7f1',house)+
      tile('DM','degree_minutes',portrait?208:626,portrait?33:-57,portrait?184:190,'#faf3e7')+
      tile('','system_status',portrait?8:832,portrait?123:-57,portrait?384:318,'#f2f0f8','',portrait?54:78)+
      (this.config.demo?`<text class="demo-label" x="${portrait?390:1140}" y="${portrait?188:30}" text-anchor="end">Demo</text>`:'');
  }
  available(s) { return !!s && !['unknown','unavailable',''].includes(s.state); }
  value(key) {
    const s = this.state(key);
    if (!this.available(s)) return '—';
    const n = Number(s.state);
    return esc(Number.isFinite(n) ? new Intl.NumberFormat(undefined,{maximumFractionDigits:1}).format(n) : s.state);
  }
  unit(key) { return esc(this.state(key)?.attributes?.unit_of_measurement ?? readings[key][1]); }
  metric(key) { return `<div class="metric"><span>${readings[key][0]}</span><b>${this.value(key)} ${this.available(this.state(key)) ? this.unit(key) : ''}</b></div>`; }
  heatValue(key) {
    const n=this._heat[key];
    return n===null?'—':`${new Intl.NumberFormat(undefined,{maximumFractionDigits:2}).format(n)} kW`;
  }
  copLabel(x,y,running) {
    const cop=running && Number.isFinite(this._heat.cop)?this._heat.cop:null;
    const value=cop===null?'—':new Intl.NumberFormat(undefined,{maximumFractionDigits:1}).format(cop);
    return `<g data-cop><title>Estimated heating COP = condenser Q / compressor P. Excludes inline heater; based on the air-side sensible heat estimate.</title><text class="energy" x="${x}" y="${y}" text-anchor="middle">COP ≈ ${value}</text></g>`;
  }
  sensor(id,key,x,y,tx,ty,anchor='start') {
    return `<g class="sensor" data-sensor="${id}"><title>${id} · ${readings[key][0]}</title><path class="sensor-leader" d="M${x} ${y}L${tx} ${ty-8}"/><circle class="sensor-dot" cx="${x}" cy="${y}" r="3"/><text x="${tx}" y="${ty}" text-anchor="${anchor}"><tspan class="sensor-code">${id}</tspan><tspan x="${tx}" dy="18">${this.value(key)} ${this.available(this.state(key))?this.unit(key):''}</tspan></text></g>`;
  }
  showerLabel(x,y,anchor='start') {
    const result=calculateShowerTime(this._hass?.states||{},this.config.entities,this.config.shower);
    const value=result?`${result.estimated?'≈ ':''}${Math.floor(result.minutes)} min`:'— min';
    const title=result?.estimated?`Estimated shower time: ${result.volume} L tank, average BT6/BT7, ${result.target}°C shower, ${result.cold}°C cold inlet, ${result.flow} L/min. Ideal mixing; stratification and draw-off cooling are not resolved.`:'Available shower time; reported minutes when exposed, otherwise estimate needs BT6 and BT7.';
    return `<g data-shower="${result?.estimated?'estimated':result?'reported':'unavailable'}"><title>${esc(title)}</title><text class="shower" x="${x}" y="${y}" text-anchor="${anchor}">${value}</text></g>`;
  }

  diagram(portrait,a) {
    const prefix=portrait?'p':'l';
    const pipe=(name,d,color,active)=>`<g data-flow="${name}"><path class="pipe ${color}" d="${d}"/><path class="pipe flow ${active?'':'paused'} ${color.startsWith('air')?color:''}" d="${d}"/></g>`;
    const arrow=(x,y,angle,color)=>`<path class="direction ${color}" d="M-5 -4L1 0L-5 4" transform="translate(${x} ${y}) rotate(${angle})"/>`;
    const sensor=(...args)=>this.sensor(...args);
    const compressor=(x,y)=>`<circle class="node" cx="${x}" cy="${y}" r="25"/><path d="M${x-9} ${y+11}L${x+14} ${y}L${x-9} ${y-11}Z" fill="#9171ba"/><text x="${x}" y="${y+48}" text-anchor="middle">${this.value('compressor_frequency')} ${this.unit('compressor_frequency')}</text><text x="${x}" y="${y+70}" text-anchor="middle" class="energy">P = ${this.heatValue('compressor')}</text>`;
    const heater=(x,y)=>`<g data-component="heater"><title>EB1 · common immersion heater before QN10</title><rect class="node" x="${x-32}" y="${y-18}" width="64" height="36" rx="9"/><path d="M${x-23} ${y}H${x-16}L${x-10} ${y-10}L${x-3} ${y+10}L${x+4} ${y-10}L${x+10} ${y}H${x+23}" fill="none" stroke="#dd8051" stroke-width="2"/><text x="${x}" y="${y+43}" text-anchor="middle">${this.value('heater_power')} ${this.unit('heater_power')} (${this.heaterLimit()})</text></g>`;
    const valve=(x,y)=>`<g data-component="diverter"><title>QN10 · changeover valve, heating or DHW</title><circle class="node" cx="${x}" cy="${y}" r="9"/><text class="sensor-code" x="${x-14}" y="${y+32}">QN10</text></g>`;
    const radiator=(x,y)=>`<rect class="node" x="${x-40}" y="${y}" width="80" height="50" rx="9"/><path d="M${x-26} ${y+10}V${y+40}M${x-13} ${y+10}V${y+40}M${x} ${y+10}V${y+40}M${x+13} ${y+10}V${y+40}M${x+26} ${y+10}V${y+40}" stroke="#dd8051" stroke-width="3"/>`;
    const pump=(x,y,angle,tx,ty)=>`<g data-component="circulation-pump"><title>GP1 · heating-medium pump on the common return to the condenser</title><circle class="node" cx="${x}" cy="${y}" r="14"/><path d="M-7 -8L9 0L-7 8Z" fill="#5a96bf" transform="translate(${x} ${y}) rotate(${angle})"/><text x="${tx}" y="${ty}" text-anchor="middle">${this.value('pump_speed')} %</text></g>`;
    const fan=(x,y)=>{
      const value=Number(this.state('fan_speed')?.state);
      const speed=this.available(this.state('fan_speed')) && Number.isFinite(value) && value>=0 && value<=100
        ? `${this.value('fan_speed')} %` : '—';
      const blades=[0,120,240].map(angle=>`<path d="M0 -2C-5 -3 -5 -9 0 -9C3 -9 3 -5 1 -2Z" transform="rotate(${angle})"/>`).join('');
      return `<g data-component="exhaust-fan"><title>GQ2 · exhaust fan on the discharge duct after the evaporator</title><circle class="node" cx="${x}" cy="${y}" r="12"/><g transform="translate(${x} ${y})" fill="#3988c2">${blades}<circle r="1.8"/></g><text x="${x+18}" y="${y+4}" data-reading="fan_speed">${speed}</text></g>`;
    };
    const shell=portrait?'0 -65 400 1335':'0 -65 1160 620';
    const desc='BT20 inlet air and BT21 outlet air are on the air duct. BT14 hot gas, BT17 suction, BT15 liquid line and BT16 evaporator are on the refrigerant side. BT12 is before the common heater; BT63 is after it and before QN10. BT61 and BT62 are on the heating circuit after the buffer. BT7 and BT6 are tank sensors. Arrows show normal flow; motion is illustrative, not measured flow.';
    return `<svg class="${portrait?'portrait':'landscape'}" viewBox="${shell}" role="img" aria-labelledby="${prefix}-title ${prefix}-desc"><title id="${prefix}-title">Combined F750 refrigerant and hydraulic circuits</title><desc id="${prefix}-desc">${desc}</desc>${this.ambientDeck(portrait)}<g transform="translate(0 ${portrait?160:0})">${portrait?`
      <rect x="6" y="35" width="388" height="410" rx="18" fill="#f6faf9"/><rect x="6" y="450" width="388" height="650" rx="18" fill="#faf8f5"/>
      ${pipe('refrigerant-suction','M100 210V130H195','ref-low',a.refrigerant)}
      ${pipe('refrigerant-discharge','M245 130H345V400H250','ref-high',a.refrigerant)}
      ${pipe('refrigerant-liquid','M170 400H100V365','ref-high',a.refrigerant)}
      ${pipe('refrigerant-evaporator','M100 335V270','ref-low',a.refrigerant)}
      ${pipe('air-inlet','M30 100V230H70','air-in',a.air)}
      ${pipe('air-outlet','M70 250H30V369','air-out',a.air)}
      ${arrow(30,205,90,'air-in')}${arrow(30,330,90,'air-out')}${arrow(310,130,0,'ref-high')}${arrow(100,295,-90,'ref-low')}
      <rect class="node" x="70" y="210" width="60" height="60" rx="12"/><path d="M80 220L91 232L80 244L91 258M120 220L109 232L120 244L109 258" fill="none" stroke="#67aaa6" stroke-width="2"/>
      ${compressor(220,130)}<path class="node" d="M89 335L111 365V335L89 365Z"/>
      <rect class="node" x="170" y="375" width="80" height="80" rx="12"/><path d="M170 400H250" stroke="#9171ba" stroke-width="5"/><path d="M170 432H250" stroke="#dd8051" stroke-width="5"/><path d="M178 413L190 421L202 413L214 421L226 413L240 421" fill="none" stroke="#b5c8d1" stroke-width="2"/>
      ${sensor('BT20','exhaust_air',30,155,8,65)}
      ${sensor('BT21','leaving_air',30,310,8,380)}
      ${fan(30,352)}
      ${sensor('BT17','suction',150,130,140,70)}
      ${sensor('BT14','hot_gas',300,130,350,70,'end')}
      ${sensor('BT16','evaporator',100,240,160,235)}<text x="160" y="285" class="energy">Q = ${this.heatValue('qEvaporator')}</text>
      ${sensor('BT15','condenser',130,400,210,333,'end')}${this.copLabel(270,345,a.refrigerant)}
      ${pipe('water-common-supply','M250 432H370V535H220','hot',a.water)}
      ${pipe('water-heating-supply','M220 535H95V790','hot',a.heating)}
      ${pipe('water-dhw-supply','M220 535V640H310V875','hot',a.dhw)}
      ${pipe('water-heating-return','M95 840V1060','cold',a.heating)}
      ${pipe('water-dhw-coil','M310 875Q340 895 310 915Q280 935 310 955','hot',a.dhw)}
      ${pipe('water-dhw-return','M310 955V1060H95','cold',a.dhw)}
      ${pipe('water-common-return','M95 1060H15V432H170','cold',a.water)}
      ${arrow(370,505,90,'hot')}${arrow(270,535,180,'hot')}${arrow(95,680,90,'hot')}${arrow(310,790,90,'hot')}${arrow(95,1010,90,'cold')}${arrow(225,1060,180,'cold')}${arrow(15,650,-90,'cold')}
      ${heater(320,535)}${valve(220,535)}${radiator(95,790)}${pump(15,700,-90,48,732)}
      <rect class="node" x="270" y="850" width="90" height="145" rx="22"/><path class="pipe hot" d="M310 850V875Q340 895 310 915Q280 935 310 955"/><path class="pipe cold" d="M310 955V995"/><path class="pipe flow ${a.dhw?'':'paused'}" d="M310 850V875Q340 895 310 915Q280 935 310 955V995"/>
      ${sensor('BT12','condenser_water_out',310,432,315,470,'end')}
      ${sensor('BT3','return',105,432,115,470)}<text x="210" y="510" text-anchor="middle" class="energy">Q = ${this.heatValue('qCondenser')}</text>
      ${sensor('BT63','heater_out',250,535,268,595,'end')}
      ${sensor('BT61','heating_supply',95,765,150,750)}
      ${sensor('BT62','heating_return',95,990,150,1005)}
      ${this.showerLabel(315,1020,'middle')}${sensor('BT7','hot_water',350,870,380,825,'end')}
      ${sensor('BT6','hot_water_charge',350,970,380,1020,'end')}
    `:`
      <rect x="6" y="35" width="545" height="505" rx="18" fill="#f6faf9"/><rect x="560" y="35" width="590" height="505" rx="18" fill="#faf8f5"/>
      ${pipe('refrigerant-suction','M165 220V130H295','ref-low',a.refrigerant)}
      ${pipe('refrigerant-discharge','M345 130H466V220','ref-high',a.refrigerant)}
      ${pipe('refrigerant-liquid','M466 300V410H332','ref-high',a.refrigerant)}
      ${pipe('refrigerant-evaporator','M308 410H165V300','ref-low',a.refrigerant)}
      ${pipe('air-inlet','M65 115V240H120','air-in',a.air)}${pipe('air-outlet','M120 280H55V433','air-out',a.air)}
      ${arrow(65,210,90,'air-in')}${arrow(55,394,90,'air-out')}${arrow(430,130,0,'ref-high')}${arrow(165,360,-90,'ref-low')}
      <rect class="node" x="120" y="220" width="90" height="80" rx="12"/><path d="M132 233L145 247L132 261L145 285M198 233L185 247L198 261L185 285" fill="none" stroke="#67aaa6" stroke-width="2"/>
      ${compressor(320,130)}<path class="node" d="M308 398L332 422V398L308 422Z"/>
      <rect class="node" x="440" y="220" width="104" height="80" rx="12"/><path d="M466 220V300" stroke="#9171ba" stroke-width="5"/><path d="M518 220V300" stroke="#dd8051" stroke-width="5"/><path d="M486 231L498 243L486 255L498 267L486 279L498 290" fill="none" stroke="#b5c8d1" stroke-width="2"/>
      ${sensor('BT20','exhaust_air',65,175,12,95)}${sensor('BT21','leaving_air',55,375,12,455)}
      ${fan(55,416)}
      ${sensor('BT17','suction',230,130,200,85)}${sensor('BT14','hot_gas',400,130,430,85,'end')}
      ${sensor('BT16','evaporator',165,260,245,250)}<text x="245" y="302" class="energy">Q = ${this.heatValue('qEvaporator')}</text>
      ${sensor('BT15','condenser',466,350,425,345,'end')}${this.copLabel(320,355,a.refrigerant)}
      ${pipe('water-common-supply','M518 220V115H790','hot',a.water)}
      ${pipe('water-heating-supply','M790 115H970V240','hot',a.heating)}
      ${pipe('water-dhw-supply','M790 115V335','hot',a.dhw)}
      ${pipe('water-heating-return','M970 290V470H790','cold',a.heating)}
      ${pipe('water-dhw-coil','M790 335Q830 350 790 370Q750 390 790 410','hot',a.dhw)}
      ${pipe('water-dhw-return','M790 410V470','cold',a.dhw)}
      ${pipe('water-common-return','M790 470H518V300','cold',a.water)}
      ${arrow(590,115,0,'hot')}${arrow(850,115,0,'hot')}${arrow(970,220,90,'hot')}${arrow(790,275,90,'hot')}${arrow(970,420,90,'cold')}${arrow(590,470,180,'cold')}
      ${heater(660,115)}${valve(790,115)}${radiator(970,240)}${pump(640,470,180,640,510)}
      <rect class="node" x="735" y="310" width="110" height="130" rx="24"/><path class="pipe hot" d="M790 310V335Q830 350 790 370Q750 390 790 410"/><path class="pipe cold" d="M790 410V440"/><path class="pipe flow ${a.dhw?'':'paused'}" d="M790 310V335Q830 350 790 370Q750 390 790 410V440"/>
      ${sensor('BT12','condenser_water_out',560,115,560,65)}${sensor('BT63','heater_out',730,115,740,65,'end')}
      ${sensor('BT3','return',550,470,560,510)}<text x="590" y="345" class="energy">Q = ${this.heatValue('qCondenser')}</text>
      ${sensor('BT61','heating_supply',970,205,1030,190)}${sensor('BT62','heating_return',970,390,1030,405)}
      ${this.showerLabel(790,463,'middle')}${sensor('BT7','hot_water',835,335,875,325)}${sensor('BT6','hot_water_charge',835,415,875,445)}
    `}</g></svg>`;
  }
  render() {
    if (!this.config) return;
    const frequency=this.state('compressor_frequency');
    const status=normalize(this.state('compressor_status')?.state);
    const explicitOff=/^(0|20|100|false)$/.test(status) || /(?:^| )(?:off|stopped|stopping|blocked|disabled|standby)(?: |$)/.test(status);
    const running=this.available(frequency) && Number(frequency.state)>0 && !explicitOff;
    const mode=normalize(this.state('operation')?.state);
    const water=running || (this.available(this.state('heater_power')) && Number(this.state('heater_power').state)>0);
    const dhw=/hot water|dhw/.test(mode),heating=!dhw && /heating/.test(mode);
    const air=['air_flow','reference_air_flow'].some(k=>this.available(this.state(k)) && Number(this.state(k).state)>0);
    const activity={refrigerant:running,water,heating:water&&heating,dhw:water&&dhw,air};
    if(!this._referenceFlows) {
      try {const saved=JSON.parse(localStorage.getItem('nibe-f750-reference-flows'));this._referenceFlows=saved && typeof saved==='object' && !Array.isArray(saved)?saved:{};}
      catch {this._referenceFlows={};}
    }
    const previousFlows=JSON.stringify(this._referenceFlows);
    this._heat=calculateHeat(this._hass?.states || {},this.config.entities,this._referenceFlows);
    if(JSON.stringify(this._referenceFlows)!==previousFlows) {
      try {localStorage.setItem('nibe-f750-reference-flows',JSON.stringify(this._referenceFlows));} catch {}
    }
    this.shadowRoot.innerHTML = `<style>${css}</style><ha-card><div class="body">
      <section class="panel schematic">
      <div class="scheme-scroll" tabindex="0" role="region" aria-label="Combined circuit diagram">
      ${this.diagram(false,activity)}${this.diagram(true,activity)}</div>
      </section>
      ${!this._manual && (!this._selectedDevice || this._discoveryFailed) ? `<div class="setup"><p>${esc(this._discoveryMessage)}</p>${this._devices?.length>1 ? `<label for="device">Heat pump</label><select id="device"><option value="">Choose a heat pump</option>${this._devices.map(d=>`<option value="${esc(d.id)}" ${d.id===(this._selectedDevice || this.config.device_id)?'selected':''}>${esc(d.name_by_user || d.name || d.model || d.id)}</option>`).join('')}</select>`:''}<button id="discover">Retry discovery</button></div>`:''}
      </div></ha-card>`;
    this.shadowRoot.getElementById('discover')?.addEventListener('click',()=>this.discover(true));
    this.shadowRoot.getElementById('device')?.addEventListener('change',e=>{this._selectedDevice=e.target.value;this.discover(true);});
  }
}
if (!customElements.get('nibe-f750-card')) customElements.define('nibe-f750-card', NibeF750Card);
window.customCards = window.customCards || [];
window.customCards.push({type:'nibe-f750-card',name:'NIBE F750 Dashboard',description:'F750 system diagram using built-in myUplink entities.',preview:false});

// Smart Control included in the single HACS resource.
{
/* NIBE Smart Control — planning card with optional HA backend. MIT. */
const finite=v=>typeof v==='number'?Number.isFinite(v):typeof v==='string'&&v.trim()!==''&&Number.isFinite(Number(v));
const stamp=v=>typeof v==='string'&&/(Z|[+-]\d{2}:\d{2})$/.test(v)?Date.parse(v):NaN;
const escapeHTML=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
// Forecasts carry actual simulated activity, rather than Normal permission.
function chartActivity(rows,start,end) {
  if(!Array.isArray(rows))return null; // Legacy quarter-hour forecast.
  const time=v=>Number.isFinite(v)?v<1e12?v*1000:v:NaN;
  const result=[];
  for(const row of rows){
    const a=Math.max(start,time(row.start)),b=Math.min(end,time(row.end));
    if(!Number.isFinite(a)||!Number.isFinite(b)||b<=a||!['dhw','heat','off'].includes(row.action))continue;
    result.push({start:a,end:b,action:row.action,inline_kw:Number.isFinite(row.inline_kw)&&row.inline_kw>0?row.inline_kw:0});
  }
  result.sort((a,b)=>a.start-b.start);
  const valid=[];
  for(const r of result){const end=valid.at(-1)?.end??start;if(r.start<end-1)continue;r.start=Math.max(r.start,end);if(r.end>r.start)valid.push(r);}
  return valid;
}
function normalizePrices(rows,{unit,currency='SEK',vat_percent=0,extra_per_kwh=0}={}) {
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
function normalizeForecast(rows,unit) {
  if(!['°C','°F'].includes(unit)||!Array.isArray(rows)) throw Error('An hourly weather forecast with temperature units is required.');
  const forecast=rows.map(r=>{
    const time=stamp(r.datetime),temp=r.temperature;
    if(!Number.isFinite(time)||!finite(temp)) throw Error('Invalid weather forecast point.');
    return {time,temp:unit==='°F'?(Number(temp)-32)*5/9:Number(temp)};
  }).sort((a,b)=>a.time-b.time);
  for(let i=1;i<forecast.length;i++) if(forecast[i].time===forecast[i-1].time) throw Error('Duplicate forecast timestamps.');
  return forecast;
}
function buildTimeline(prices,weather,now=Date.now(),hours=24) {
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
function linkedCircuitTargets(c1Target,c2Room) {
  return {c1:finite(c1Target)?Number(c1Target):null,c2:finite(c1Target)&&finite(c2Room)?Math.min(Math.ceil(Number(c2Room)),Number(c1Target)):null};
}
function validateModel(m) {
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
function planHeat(slots,model,initial,{beam=600}={}) {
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
async function fetchMarket(hass,config,registry,weatherId,priceId) {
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
  return {id,state,inline,status:id.startsWith('switch.')?state?.attributes?.status:states['sensor.nibe_smart_control_status']?.state};
}
const style=`
#inline-heater{display:inline-flex;align-items:center;gap:9px;text-align:left;color:#233747;background:#fff;border-color:#cbd9df}
#inline-heater:focus-visible{outline:2px solid #286e59;outline-offset:2px}
#inline-heater:disabled{opacity:.65;cursor:default}
.inline-heater-text{display:grid;gap:2px}
.inline-heater-status{font-size:11px;color:#526674}
.inline-heater-track{flex:0 0 32px;height:18px;border-radius:10px;background:#667885;position:relative}
.inline-heater-track::after{content:'';position:absolute;top:3px;left:3px;width:12px;height:12px;border-radius:50%;background:#fff}
#inline-heater[aria-checked="true"] .inline-heater-track{background:#286e59}
#inline-heater[aria-checked="true"] .inline-heater-track::after{transform:translateX(14px)}
#inline-heater[aria-checked="true"] .inline-heater-status{color:#286e59}
.plan-journal{margin-bottom:18px}.plan-journal p{overflow-wrap:anywhere}.plan-journal details{margin-top:8px}.plan-journal ol{list-style:none;padding:0;margin:6px 0 0}.plan-journal li+li{border-top:1px solid #e1e9ed;padding-top:8px}
.interactive-chart svg{touch-action:pan-y;cursor:crosshair;outline-offset:3px}.chart-toolbar{display:flex;gap:5px;align-items:center;margin-bottom:8px;flex-wrap:wrap}.chart-toolbar button{min-width:38px;padding:5px 9px;font-size:12px}.chart-span{font-size:11px;color:#617584;margin-left:auto}.chart-inspector{min-height:40px;font-size:11px;color:#496171;line-height:1.6;padding:8px 0;overflow-wrap:anywhere}.chart-options{margin:0;font-size:11px}.chart-choices{display:flex;flex-wrap:wrap;gap:0 14px}.chart-choices label{display:flex;align-items:center;gap:6px;margin:0;min-height:42px;font-size:11px}.chart-choices input{width:17px;height:17px;accent-color:#286e59}svg [data-point-label]{font-size:9px;paint-order:stroke;stroke:#fff;stroke-width:3px;fill:#233747} :host{display:block;font-family:Inter,system-ui,sans-serif;color:#233747;container-type:inline-size;color-scheme:light}*{box-sizing:border-box}ha-card{display:block;background:#fff;border:1px solid #dbe6e9;border-radius:22px;overflow:hidden}header{padding:22px 24px;display:flex;align-items:center;justify-content:space-between;border-bottom:1px solid #e7edef;gap:14px}h1{font-size:22px;letter-spacing:-.03em;margin:4px 0;font-weight:600}h2{font-size:14px;margin:0 0 12px}p{font-size:12px;color:#617584;line-height:1.6;margin:8px 0}.eyebrow{color:#497c6b;font-size:10px;letter-spacing:.15em;font-weight:700}.badge{font-size:11px;white-space:nowrap;color:#876320;background:#fff8e9;border:1px solid #eadab8;border-radius:20px;padding:7px 10px}.body{padding:22px 24px}.decision{padding:18px 20px;border-radius:15px;background:#f0f8f4;border:1px solid #d8eae1;margin-bottom:18px}.prediction{padding:16px 18px;border:1px solid #d8eae1;border-radius:15px;margin-bottom:18px}.prediction strong{font-size:16px}.decision strong{font-size:18px;font-weight:600}.facts{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-bottom:20px}.fact{padding:14px;background:#f7f9fa;border-radius:12px}.label{font-size:11px;color:#647b89}.value{font-size:22px;letter-spacing:-.04em;margin-top:7px}.value small{font-size:11px;letter-spacing:0}.plots{display:grid;grid-template-columns:1fr;gap:18px}.plot{border:1px solid #e1e9ed;border-radius:15px;padding:16px;min-width:0}svg{width:100%;height:auto;display:block}svg text{font-family:inherit;font-size:10px;fill:#647b89}.legend{display:flex;gap:14px;flex-wrap:wrap;font-size:11px;color:#647b89}.legend i{display:inline-block;width:9px;height:9px;border-radius:3px;margin-right:5px}.zones{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:18px}.zone{border:1px solid #e1e9ed;border-radius:13px;padding:14px}.zone strong{font-size:17px}.zone .label{margin-top:7px}.schedule{width:100%;border-collapse:collapse;font-size:12px;margin-top:8px}.schedule td,.schedule th{text-align:left;padding:10px 6px;border-bottom:1px solid #edf1f3}.schedule th{font-size:10px;color:#647b89;font-weight:500}details{margin-top:18px;font-size:12px;color:#617584}summary{cursor:pointer;padding:6px 0}button,select{font:inherit;color:#286e59;background:#f0f8f4;border:1px solid #c6ded3;border-radius:10px;padding:9px 12px;cursor:pointer;max-width:100%;min-height:42px}select{background:#fff;width:100%;color:#233747}label{display:block;font-size:12px;margin:12px 0 6px}.error{background:#fff8eb;border:1px solid #efdfbf;padding:14px;border-radius:12px;margin-bottom:16px}.controls{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;margin-top:18px}.source{font-size:11px;color:#617584}.empty{padding:18px;border:1px dashed #ccdce2;border-radius:12px}@container(max-width:600px){header,.body{padding:16px}.facts{gap:8px}.fact{padding:12px}.value{font-size:19px}.zones{grid-template-columns:1fr}h1{font-size:20px}.badge{font-size:10px;padding:6px}.decision{padding:16px}.schedule td{font-size:11px}}`;
if(globalThis.customElements&&!customElements.get('nibe-f750-smart-card')) {
  class F750SmartCard extends HTMLElement {
    constructor(){super();this.attachShadow({mode:'open'});this._busy=false;this._charts={};this._chartData={};try{this._charts=JSON.parse(localStorage.getItem('nibe-f750-chart-preferences')||'{}');}catch{}}
    setConfig(c){this.config={area:'SE3',currency:'SEK',horizon_hours:24,...c};this._registry=null;this._lastFetch=0;this._market=null;this._plan=null;this._initial=null;this._slots=[];this._telemetry=null;this._error='';this.render();this.refresh();}
    set hass(h){
      this._hass=h;this.refreshIndoorHistory();this.refresh();
      const b=backendControl(h.states),{forecast,plan_journal}=this.forecastAttributes();
      const journalRevision=Array.isArray(plan_journal)?plan_journal.map(entry=>`${entry.time}:${entry.narrated}`).join(','):'';
      const signature=[b.id,b.state?.state,b.status,b.inline?.[0],b.inline?.[1]?.state,JSON.stringify(b.state?.attributes?.control||{}),b.state?.attributes?.learning?.windows,b.state?.attributes?.targets?.join(','),...['sensor.ovanvaning_temperature','sensor.nedervaning_temperature','number.vp_heating_offset_climate_system_1','number.vp_heating_offset_climate_system_2','sensor.vp_power_internal_add_heat'].map(id=>h.states?.[id]?.state),forecast?.generated_at,forecast?.status,journalRevision,this.electricityData()?.updated_at].join('/');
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
    decisionDetails(prediction,control,targets){
      if(this.config.demo)return '';
      const m=prediction?.model||{},number=v=>finite(v)?Number(v):null;
      const lo=number(control?.room_min_c??m.room_min_c),hi=number(control?.room_max_c??m.room_max_c),preferred=number(control?.target_c??control?.room_target_c??m.room_target_c??targets?.[0]);
      const enabled=backendControl(this._hass?.states).state?.state==='on';
      const actual=number(this._hass?.states?.['number.vp_heating_offset_climate_system_1']?.state),selected=enabled&&this.planIsActive(prediction)?number(control?.offset_c1):null,due=enabled?number(control?.command_not_before):null,tz=this._hass?.config?.time_zone||'Europe/Stockholm';
      const now=Date.now()/1000,slot=prediction?.steps?.find(s=>s.start<=now&&s.end>now),actualDhw=this._hass?.states?.['select.vp_comfort_mode']?.state,requested=control?.dhw;
      const comfort=lo!==null&&hi!==null?`Comfort ${round(lo)}–${round(hi)} °C${preferred!==null?` · preferred ${round(preferred)} °C`:''}`:preferred!==null?`Preferred ${round(preferred)} °C`:'';
      const offset=actual!==null?`Offset ${round(actual)}${selected!==null&&selected!==actual?` → ${round(selected)}`:''}`:selected!==null?`Selected offset ${round(selected)}`:'';
      const next=due!==null&&due>now?`Next permitted update ${clock(due*1000,tz)}`:'';
      const dhw=actualDhw&&['Normal','Economy','Lux'].includes(actualDhw)?`DHW ${actualDhw}${requested&&requested!==actualDhw?` → ${requested}`:''} · ${actualDhw==='Economy'?'charging deferred':this.planIsActive(prediction)&&slot?.action==='dhw'?'charging predicted':'charging permitted'}`:requested?`DHW ${requested} requested`:'';
      const inlineHeat=control?.inline_heat;
      const inline=['Scheduled','Permitted during planned window','Returning to 0 kW'].includes(inlineHeat?.state)
        ? [inlineHeat.state,inlineHeat.start!=null?`next ${clock(inlineHeat.start*1000,tz)}`:'',
            inlineHeat.end!=null?`until ${clock(inlineHeat.end*1000,tz)}`:''].filter(Boolean).join(' · ') : '';
      const inlineWindows=(prediction?.inline_plan?.windows||[]).filter(w=>w.end>now)
        .map(w=>`${when(w.start*1000,tz)}–${clock(w.end*1000,tz)}, up to ${round(w.kw)} kW`);
      return `${comfort?`<p data-comfort>${escapeHTML(comfort)}</p>`:''}${offset||next?`<p data-offset>${escapeHTML([offset,next].filter(Boolean).join(' · '))}</p>`:''}${dhw?`<p data-dhw>${escapeHTML(dhw)}</p>`:''}${inline?`<p data-inline-heat>Inline heat · ${escapeHTML(inline)}</p>`:''}${inlineWindows.length?`<p data-inline-windows>${escapeHTML(inlineWindows.join(' · '))}</p>`:''}`;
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
    chartShell(kind,svg,data){
      this._chartData[kind]=data;const state=this.chartState(kind);
      const choices=kind==='price'?[['price','Price'],['predicted','Predicted kW'],['actual','Observed kW estimate'],['schedule','Schedule colours'],['inline','Inline estimate']]:kind==='indoor'?[['c1','C1 · Upstairs'],['c2','C2 · Downstairs']]:data.hasRaw?[['temperature','Local forecast'],['weatherRaw','Source forecast']]:[['temperature','Temperature']];
      return `<div class="interactive-chart" data-chart="${kind}"><div class="chart-toolbar" role="group" aria-label="${kind==='price'?'Prices':kind==='indoor'?'Indoor temperature':'Weather'} chart navigation"><button data-nav="back" aria-label="Earlier interval">‹</button><button data-nav="in" aria-label="Zoom in">＋</button><button data-nav="out" aria-label="Zoom out">−</button><button data-nav="forward" aria-label="Later interval">›</button><button data-nav="reset">Reset</button><span class="chart-span">${round((data.end-data.start)/3600000,1)} h</span></div>${svg.replace('<svg ','<svg tabindex="0" ' ).replace('</svg>',`<line data-crosshair visibility="hidden" y1="${data.top}" y2="${data.height-data.bottom}" stroke="#647b89" stroke-dasharray="3 3"/></svg>`)}<div class="chart-inspector" aria-live="polite">Tap or hover to inspect</div><details class="chart-options" ${state.options?'open':''}><summary>Data & labels</summary><div class="chart-choices">${[...choices,['labels','Point labels']].map(([key,label])=>`<label><input type="checkbox" data-option="${key}" ${key==='labels'?state.labels?'checked':'':state[key]!==false?'checked':''}>${label}</label>`).join('')}</div></details></div>`;
    }
    inspectChart(kind,time){
      const d=this._chartData[kind],root=this.shadowRoot.querySelector(`[data-chart="${kind}"]`);if(!d||!root)return;
      const rows=d.points.filter(r=>r.end>d.start&&r.start<d.end);if(!rows.length)return;
      const row=rows.find(r=>r.start<=time&&r.end>time)||rows.reduce((a,b)=>Math.abs(b.start-time)<Math.abs(a.start-time)?b:a);
      this.chartState(kind).selected=row.start;
      const c=this.chartState(kind),values=[];
      if(kind==='price'){
        if(c.price!==false&&Number.isFinite(row.price))values.push(`Price ${round(row.price,3)} SEK/kWh`);
        if(c.predicted!==false&&Number.isFinite(row.predicted_kw))values.push(`Predicted ${round(row.predicted_kw,2)} kW`);
        if(c.actual!==false&&row.start<Date.now()&&Number.isFinite(row.actual_kw))values.push(`Observed estimate ${round(row.actual_kw,2)} kW`);
        const estimate=chartActivity(row.inline_estimate,row.start,row.end);
        const inlineKw=estimate?.length
          ? estimate.reduce((sum,s)=>sum+s.inline_kw*(s.end-s.start),0)/(row.end-row.start)
          : row.inline_kw;
        if(c.inline!==false&&Number.isFinite(inlineKw))values.push(`Inline estimate ${round(inlineKw,2)} kW`);
        if(c.schedule!==false&&row.action){
          const activity=chartActivity(row.activity,row.start,row.end);
          if(row.end>Date.now()&&!this.planIsActive(Object.values(this._hass?.states||{}).find(s=>s.attributes?.forecast)?.attributes.forecast))values.push('Schedule inactive');
          else if(activity){for(const mode of ['dhw','heat','off']){const seconds=activity.filter(s=>s.action===mode).reduce((n,s)=>n+(s.end-s.start)/1000,0);if(seconds>0)values.push(`${mode==='dhw'?'DHW':mode==='heat'?'Heating':'Coast'} ${seconds<60?round(seconds,1)+' s':round(seconds/60,1)+' min'}`);}}
          else values.push(row.action==='off'?'Coast':row.action==='dhw'?'DHW':'Heating');
        }
      } else if(kind==='indoor'){for(const key of ['c1','c2'])if(c[key]!==false&&Number.isFinite(row[key]))values.push(`${key.toUpperCase()} ${round(row[key],2)} °C`);values.push(row.start>Date.now()?'Plan prediction':'Recorded');
      } else {
        if(c.temperature!==false)values.push(`${d.hasRaw?'Local ':''}${round(row.outdoor,2)} °C`);
        if(d.hasRaw&&c.weatherRaw!==false&&Number.isFinite(row.outdoor_raw))values.push(`Source ${round(row.outdoor_raw,2)} °C`);
      }
      root.querySelector('.chart-inspector').textContent=`${clock(row.start,d.tz)}–${clock(row.end,d.tz)} · ${values.join(' · ')||'No selected data available'}`;
      const line=root.querySelector('[data-crosshair]'),x=d.left+(Math.max(d.start,row.start)-d.start)/(d.end-d.start)*(d.width-d.left-d.right);
      line.setAttribute('x1',x);line.setAttribute('x2',x);line.setAttribute('visibility','visible');
    }
    bindCharts(){
      for(const root of this.shadowRoot.querySelectorAll('[data-chart]')){
        const kind=root.dataset.chart,d=this._chartData[kind],state=this.chartState(kind),svg=root.querySelector('svg');
        for(const line of root.querySelectorAll('[data-series]'))line.style.display=state[line.dataset.series]===false?'none':'';
        for(const bar of root.querySelectorAll('rect[data-schedule]'))bar.style.display=state.price===false?'none':'';
        root.querySelectorAll('[data-nav]').forEach(button=>button.onclick=()=>{
          const span=d.end-d.start,center=(d.start+d.end)/2,action=button.dataset.nav;
          if(action==='reset'){state.range=null;delete state.selected;this.render();}
          else this.chartWindow(kind,span*(action==='in'?.5:action==='out'?2:1),center+(action==='back'?-.5:action==='forward'?.5:0)*span);
        });
        root.querySelector('.chart-options').ontoggle=e=>{if(e.target.isConnected)state.options=e.target.open;};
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
        svg.ondblclick=()=>{state.range=null;delete state.selected;this.render();};
        svg.onwheel=e=>{if(!e.ctrlKey&&!e.metaKey)return;e.preventDefault();this.chartWindow(kind,(d.end-d.start)*(e.deltaY>0?1.3:.77),timeAt(e.clientX));};
        svg.onkeydown=e=>{
          if(['+','=','-','ArrowLeft','ArrowRight','Escape'].includes(e.key))e.preventDefault();
          if(['+','=','-'].includes(e.key))this.chartWindow(kind,(d.end-d.start)*(e.key==='-'?2:.5),(d.start+d.end)/2);
          if(e.key==='Escape'){delete state.selected;this.render();}
          if(['ArrowLeft','ArrowRight'].includes(e.key)){const rows=d.points.filter(r=>r.end>d.start&&r.start<d.end),i=rows.findIndex(r=>r.start===state.selected);const next=rows[Math.max(0,Math.min(rows.length-1,(i<0?0:i)+(e.key==='ArrowLeft'?-1:1)))];if(next)this.inspectChart(kind,next.start);}
        };
        if(state.labels){
          const rows=d.points.filter(r=>r.start>=d.start&&r.start<d.end),step=Math.max(1,Math.ceil(rows.length/5));
          rows.filter((_,i)=>i%step===0).forEach(row=>{
            const value=kind==='indoor'?(state.c1!==false?row.c1:state.c2!==false?row.c2:null):kind==='weather'?(state.temperature!==false?row.outdoor:d.hasRaw&&state.weatherRaw!==false?row.outdoor_raw:null):state.price!==false?row.price:state.predicted!==false?row.predicted_kw:state.actual!==false?row.actual_kw:null;
            if(!Number.isFinite(value))return;
            const text=document.createElementNS('http://www.w3.org/2000/svg','text');text.dataset.pointLabel='';text.setAttribute('x',d.left+(row.start-d.start)/(d.end-d.start)*(d.width-d.left-d.right));text.setAttribute('y',Math.max(d.top+10,Math.min(d.height-d.bottom-4,d.labelY(row)-6)));text.textContent=round(value,2);svg.append(text);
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
      const forecast=Object.values(this._hass?.states||{}).find(s=>s.attributes?.controller_domain==='nibe_f750'&&s.attributes?.forecast)?.attributes?.forecast;
      const scheduleActive=this.planIsActive(forecast);
      const rows=new Map((data?.history||[]).map(r=>[r.start*1000,{...r,start:r.start*1000,end:r.end*1000}]));
      const planned=(this.config.demo?this._plan?.steps:scheduleActive?forecast?.steps:[])||[];
      for(const s of planned){if(!['start','end','compressor_kw','inline_kw','price'].every(k=>Number.isFinite(s[k])))continue;const time=s.start<1e12?s.start*1000:s.start,t=Math.floor(time/quarter)*quarter;if(t<start-quarter||t>end)continue;const old=rows.get(t)||{start:t,end:t+quarter};if(t>=now||old.predicted_kw==null){Object.assign(old,{predicted_kw:s.compressor_kw+s.inline_kw,inline_kw:s.inline_kw,price:s.price,action:s.action,activity:s.activity});}rows.set(t,old);}
      for(const p of this._market?.prices||[]){for(let t=Math.floor(Math.max(p.start,start)/quarter)*quarter;t<Math.min(p.end,end);t+=quarter){if(t<p.start)continue;const row=rows.get(t)||{start:t,end:t+quarter};row.price=p.price;rows.set(t,row);}}
      const points=[];
      for(let t=Math.floor(start/quarter)*quarter;t<end;t+=quarter){
        const row=rows.get(t)||{start:t,end:t+quarter};
        if(t>=now)row.inline_estimate=scheduleActive?forecast?.inline_plan?.activity:null;
        points.push(row);
      }
      const width=Math.max(320,Math.min(760,(this._width||this.clientWidth)-80)),height=220,left=38,right=38,top=24,bottom=32;
      const pv=this.chartState('price').price===false?[]:points.map(r=>r.price).filter(Number.isFinite),lo=Math.min(0,...pv),hi=Math.max(1,...pv),powerMax=Math.max(1,...points.flatMap(r=>[this.chartState('price').predicted===false?null:r.predicted_kw,this.chartState('price').actual===false?null:r.actual_kw]).filter(Number.isFinite));
      const x=t=>left+(t-start)/(end-start)*(width-left-right),y=v=>height-bottom-(v-lo)/(hi-lo)*(height-top-bottom),yp=v=>height-bottom-v/powerMax*(height-top-bottom),tz=data?.timezone||this._hass?.config?.time_zone||'Europe/Stockholm';
      const state=this.chartState('price');
      const bars=points.filter(r=>r.end>start&&r.start<end&&Number.isFinite(r.price)).map(r=>{
        const inactive=r.end>now&&!scheduleActive,a=Math.max(start,r.start),b=Math.min(end,r.end);
        const left=x(a),barWidth=Math.max(.5,x(b)-left-1),segments=chartActivity(r.activity,a,b);
        const colour=(action,inline)=>inactive?'#e1e9ed':inline>0&&state.inline!==false?'#d59a58':state.schedule===false?'#e1e9ed':action==='heat'?'#a3c7b7':action==='dhw'?'#b0c7df':'#e1e9ed';
        const rect=(from,to,action,inline,precise,estimated=false)=>`<rect data-schedule="${inactive?'inactive':'forecast'}" data-start="${r.start}" ${estimated?`data-inline-estimate data-inline-seconds="${(to-from)/1000}"`: ''} ${precise?`data-activity="${action}" data-activity-seconds="${(to-from)/1000}"`:''} ${inline>0?`data-inline-kw="${inline}"`:''} x="${left+(from-a)/(b-a)*barWidth}" y="${Math.min(y(0),y(r.price))}" width="${(to-from)/(b-a)*barWidth}" height="${Math.max(1,Math.abs(y(r.price)-y(0)))}" fill="${colour(action,inline)}"><title>${clock(from,tz)} · ${round(r.price,3)} SEK/kWh${precise?` · ${action==='dhw'?'DHW':action==='heat'?'Heating':'Coast'} ${round((to-from)/60e3,2)} min`:estimated?` · ${round((to-from)/60e3,2)} min`:' · Quarter-hour estimate'}${inline>0?` · Inline estimate ${round(inline,2)} kW`:''}</title></rect>`;
        const schedule=segments===null?rect(a,b,r.action,r.inline_kw,false)
          :rect(a,b,'off',0,false)+(inactive?'':segments.filter(s=>s.action!=='off'||s.inline_kw>0).map(s=>rect(s.start,s.end,s.action,s.inline_kw,true)).join(''));
        const estimates=state.inline===false?[]:chartActivity(r.inline_estimate,a,b)||[];
        return schedule+estimates.filter(s=>s.inline_kw>0).map(s=>rect(s.start,s.end,s.action,s.inline_kw,false,true)).join('');
      }).join('');
      const path=(key,actual)=>{let d='',open=false;for(const r of points){const t=actual?Math.min(now,r.start+quarter/2):r.start+quarter/2,v=r[key];if(!Number.isFinite(v)||(actual&&r.start>=now)||t<start||t>end){open=false;continue;}d+=`${open?'L':'M'}${x(t)} ${yp(v)} `;open=true;}return d;};
      return this.chartShell('price',`<svg viewBox="0 0 ${width} ${height}" role="img" aria-label="Electricity prices and power"><text x="0" y="12">SEK/kWh</text><text x="${width}" y="12" text-anchor="end">kW</text>${bars}<path data-series="predicted" d="${path('predicted_kw',false)}" stroke="${scheduleActive?'#527eb5':'#8799a4'}" ${scheduleActive?'':'stroke-dasharray="4 4"'} stroke-width="2.4" fill="none"/><path data-series="actual" d="${path('actual_kw',true)}" stroke="#b6673b" stroke-width="2.4" fill="none"/><line x1="${x(now)}" x2="${x(now)}" y1="${top}" y2="${height-bottom}" stroke="#647b89" stroke-dasharray="3 4"/><text x="${x(now)+4}" y="${top+10}">Now</text><text x="0" y="${top+8}">${round(hi,2)}</text><text x="0" y="${height-bottom}">${round(lo,2)}</text><text x="${width}" y="${top+8}" text-anchor="end">${round(powerMax,1)}</text>${Array.from({length:5},(_,i)=>start+(end-start)*i/4).map(t=>`<text x="${x(t)}" y="${height-5}" text-anchor="${t===start?'start':t===end?'end':'middle'}">${clock(t,tz)}</text>`).join('')}</svg>${!scheduleActive?'<p data-plan-inactive>Future schedule inactive · archived predictions are shown for comparison.</p>':''}`,{points,start,end,width,left,right,top,bottom,height,tz,labelY:r=>this.chartState('price').price!==false?y(r.price):yp(this.chartState('price').predicted!==false?r.predicted_kw:r.actual_kw)});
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
      const active=this.planIsActive(forecast),rows=this.config.demo?this._plan?.steps:active?forecast?.steps:[];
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
      const chart=this.chartShell('indoor',`<svg viewBox="0 0 ${width} ${height}" role="img" aria-label="C1 and C2 indoor temperatures, recorded and predicted"><text x="0" y="12">°C</text>${lines}<line x1="${x(now)}" x2="${x(now)}" y1="${top}" y2="${height-bottom}" stroke="#647b89" stroke-dasharray="3 4"/><text x="${x(now)+4}" y="${top+10}">Now</text><text x="0" y="${top+8}">${round(hi,1)}</text><text x="0" y="${height-bottom}">${round(lo,1)}</text>${Array.from({length:5},(_,i)=>start+(end-start)*i/4).map((t,i)=>`<text x="${x(t)}" y="${height-5}" text-anchor="${i===0?'start':i===4?'end':'middle'}">${clock(t,tz)}</text>`).join('')}</svg>`,{points,start,end,width,left,right,top,bottom,height,tz,labelY:r=>y(state.c1!==false?r.c1:r.c2)});
      return `<section class="plot indoor-temperatures"><h2>Indoor temperature</h2>${chart}<div class="legend"><span><i style="background:#527eb5"></i>C1 · Upstairs</span><span><i style="background:#cf8053"></i>C2 · Downstairs</span><span>Solid: recorded · Dashed: plan prediction</span></div>${!this.config.demo&&!active?'<p>No active plan prediction</p>':''}${this._indoorHistoryError?`<p>${this._indoorHistoryError}</p>`:''}</section>`;
    }
    chart(kind){
      if(kind==='price')return this.pricePowerChart();
      const prediction=Object.values(this._hass?.states||{}).find(s=>s.attributes?.controller_domain==='nibe_f750'&&s.attributes?.forecast)?.attributes?.forecast;
      const suggested=!this.config.demo&&prediction?.steps?.length&&prediction.steps.every(s=>Number.isFinite(s.start))?prediction.steps.map(s=>({...s,start:s.start*1000,end:s.end*1000})):null;
      const rows=suggested||this._slots||[];if(!rows.length)return '<p>No continuous forecast interval is available.</p>';
      const tz=this._market?.tz||this._hass?.config?.time_zone||'Europe/Stockholm';
      const [start,end]=this.chartBounds('weather',rows[0].start,rows.at(-1).end);
      const points=rows.filter(r=>r.end>start&&r.start<end&&Number.isFinite(r.outdoor));
      if(!points.length)return '<p>No forecast data in this interval.</p>';
      const width=Math.max(320,Math.min(760,(this._width||this.clientWidth)-80)),height=180,left=38,right=12,top=24,bottom=32;
      const state=this.chartState('weather'),hasRaw=points.some(p=>Number.isFinite(p.outdoor_raw));
      const values=points.flatMap(p=>[state.temperature!==false?p.outdoor:null,state.weatherRaw!==false?p.outdoor_raw:null]).filter(Number.isFinite);
      const lo=Math.min(...values,0),hi=Math.max(...values,lo+1);
      const x=t=>left+(t-start)/(end-start)*(width-left-right),y=v=>height-bottom-(v-lo)/(hi-lo)*(height-top-bottom);
      const path=key=>{
        const visible=points.filter(r=>Number.isFinite(r[key]));
        return visible.map((r,i)=>`${i?'L':'M'}${x(Math.max(start,r.start))} ${y(r[key])}`).join(' ')
          +(visible.length===1?` H${x(Math.min(end,visible[0].end))}`:'');
      };
      const raw=hasRaw?`<path data-series="weatherRaw" d="${path('outdoor_raw')}" fill="none" stroke="#8a98a5" stroke-width="2" stroke-dasharray="5 4"/>`:'';
      const chart=this.chartShell('weather',`<svg viewBox="0 0 ${width} ${height}" role="img" aria-label="Outdoor temperature forecast"><text x="0" y="12">°C</text>${raw}<path data-series="temperature" d="${path('outdoor')}" fill="none" stroke="#527eb5" stroke-width="2.5"/><text x="0" y="${top+8}">${round(hi,2)}</text><text x="0" y="${height-bottom}">${round(lo,2)}</text>${Array.from({length:4},(_,i)=>start+(end-start)*i/3).map((t,i)=>`<text x="${x(t)}" y="${height-5}" text-anchor="${i===3?'end':i===0?'start':'middle'}">${clock(t,tz)}</text>`).join('')}</svg>`,{points,start,end,width,left,right,top,bottom,height,tz,hasRaw,labelY:r=>y(state.temperature!==false?r.outdoor:r.outdoor_raw)});
      return chart+(hasRaw?'<div class="legend"><span><i style="background:#527eb5"></i>Local forecast</span><span>Dashed: source forecast</span></div>':'');
    }

    forecastAttributes(){
      return Object.values(this._hass?.states||{}).find(s=>s.attributes?.controller_domain==='nibe_f750'&&s.attributes?.forecast)?.attributes||{};
    }

    planJournal(entries){
      if(this.config.demo||!Array.isArray(entries)||!entries.length)return '';
      const [current,...previous]=entries;
      const tz=this._hass?.config?.time_zone||this._market?.tz||'Europe/Stockholm';
      const open=this.shadowRoot.querySelector('.plan-journal details')?.open;
      const timestamp=entry=>escapeHTML(when(entry.time*1000,tz));
      return `<section class="plot plan-journal" aria-label="Plan journal">
        <h2>Plan journal</h2>
        <div class="label">${timestamp(current)} · ${current.narrated?'Local narration':'Built-in summary'}</div>
        <p data-journal-summary>${escapeHTML(current.text)}</p>
        ${previous.length?`<details ${open?'open':''}><summary>Earlier plans</summary><ol>${previous.map(entry=>
          `<li><div class="label">${timestamp(entry)}</div><p>${escapeHTML(entry.text)}</p></li>`).join('')}</ol></details>`:''}
      </section>`;
    }

    render(){
      if(!this.config)return;
      const backend=backendControl(this._hass?.states),controller=!this.config.demo&&backend.state,active=controller?.state==='on';
      const inlineHeater=controller&&backend.inline;
      const inlineHeaterOn=inlineHeater?.[1]?.state==='on';
      const inlineHeaterAvailable=['on','off'].includes(inlineHeater?.[1]?.state);
      const inlineHeaterStatus=inlineHeaterAvailable?(inlineHeaterOn?'Allowed':'Blocked'):'Unavailable';
      const inlineHeaterToggle=inlineHeater?`<button id="inline-heater" type="button" role="switch"
        aria-label="Inline heater" aria-checked="${inlineHeaterOn}" ${inlineHeaterAvailable?'':'disabled'}>
        <span class="inline-heater-track" aria-hidden="true"></span>
        <span class="inline-heater-text"><span>Inline heater</span>
        <strong class="inline-heater-status">${inlineHeaterStatus}</strong></span>
      </button>`:'';
      const {forecast:prediction,plan_journal}=this.forecastAttributes();
      const market=this._market,plan=this._plan,steps=plan?.steps||[],first=steps[0],current=this._slots?.[0],last=this._slots?.at(-1),model=this.config.model;
      const forecastTitle=this._error?'Waiting for usable data':active?'Smart Control enabled':first?first.inline_kw>0?'Inline heat candidate':first.action==='off'?'Coast through this interval':first.action==='dhw'?'Build hot-water reserve':'Use compressor heating':plan?.status==='coupled'?'Waiting for backend forecast':plan?.status==='infeasible'?'Model limits cannot be met':plan?.status==='insufficient'?'Waiting for a longer known horizon':plan?.status==='missing'?'Waiting for room or tank readings':'Waiting for a validated model';
      const forecastReason=this._error?'The previous plan is cleared until usable data returns.':active?'The backend checks room readings and applies planned offsets within native limits.':first?(first.inline_kw>0?'The bounded search found no compressor-only schedule within the model limits.':first.action==='off'?'The model can stay within its comfort and water limits without heating now.':first.action==='dhw'?'Heat the tank now while preserving capacity for the coming heating demand.':'Use available compressor capacity while respecting both zone limits.'):plan?.message||'Live prices and weather can be shown now. A plan needs explicit building, capacity and reserve assumptions.';
      const backendState=backend.status;
      const status=!controller?'Not running':!['on','off'].includes(controller.state)?'Controller unavailable':!active?'Paused':backendState&&!['unknown','unavailable'].includes(backendState)?backendState:'Backend update required';
      const messages={'Legacy backend detected':'Remove the old nibe_f750_trial.yaml package and restart Home Assistant. The integration is waiting to avoid duplicate controllers.', 'Write failed':'A setting request failed. Its write budget is reserved; control waits before another attempt.', 'Controller error':'The controller encountered an error. Check its Home Assistant logs.', 'Running':'Automatic heating and hot-water control is running.', 'Starting':'The controller is starting and checking its inputs.', 'Paused':'Control is paused. Any pending DHW release to Normal uses the next permitted update.', 'Waiting for readings':'Control is waiting for valid, recent room and heat-pump readings.', 'Waiting for first cycle':'Enabled. Waiting for the first scheduled control cycle.', 'Controller not responding':'The backend has not completed a control cycle recently. Check its Home Assistant automation.', 'Not running':'Add NIBE F750 Smart Control under Settings → Devices & services after installing the HACS integration.', 'Backend update required':'Update the NIBE F750 integration and restart Home Assistant.', 'Controller unavailable':'Home Assistant cannot currently read the controller state.'};
      const liveControl=backend.state?.attributes?.control,learning=backend.state?.attributes?.learning,liveTargets=backend.state?.attributes?.targets||this._telemetry?.targets;
      const inlineEstimate=prediction?.inline_plan?.windows?.reduce((total,w)=>total+w.estimated_kwh,0);
      const inlineOutlook=inlineEstimate>0?`Estimated inline heat ${round(inlineEstimate)} kWh`
        :prediction?.compressor_only?'No inline heat predicted':`Modelled extra heat ${round(prediction?.inline_kwh)} kWh`;
      const title=this.config.demo?forecastTitle:status==='Running'&&liveControl?.mode==='Adaptive'?'Adaptive control':status==='Running'&&liveControl?.mode==='Thermostat fallback'?'Temperature control':status,reason=this.config.demo?forecastReason:status==='Running'&&liveControl?.mode==='Adaptive'?liveControl.reason:status==='Running'&&liveControl?.mode==='Thermostat fallback'?(liveControl.reason||prediction?.message||'Using temperature control while the forecast planner is unavailable.'):messages[status]||'Check the controller in Home Assistant.';
      const groups=[];for(const s of steps){const p=groups.at(-1);if(p&&p.action===s.action&&p.hz===s.hz&&p.inline_kw===s.inline_kw)p.end=s.end;else groups.push({...s});}
      this.shadowRoot.innerHTML=`<style>${style}</style><ha-card><header><div><div class="eyebrow">NIBE / SMART CONTROL</div><h1>Heat ahead</h1></div><span class="badge">${this.config.demo?'Demo · planning preview':escapeHTML(status)}</span></header><div class="body">${this._error?`<div class="error">${escapeHTML(this._error)}</div>`:''}<section class="decision"><strong>${escapeHTML(title)}</strong><p>${escapeHTML(reason)}</p>${this.decisionDetails(prediction,liveControl,liveTargets)}</section>${!this.config.demo&&prediction?`<section class="prediction"><h2>Heating outlook</h2>${learning?`<p>${learning.state==='Adapting'?'Adapting to your home':'Learning your home'} · ${round(learning.observed_hours)} h observed${learning.response_error_c!=null?` · 30-min response error ${round(learning.response_error_c,2)} °C`:''}</p>`:''}<strong>${escapeHTML(prediction.message||prediction.status)}</strong>${prediction.steps?.length?`<p>Indoor average ${round(Math.min(...prediction.steps.map(s=>s.room)))}–${round(Math.max(...prediction.steps.map(s=>s.room)))} °C · hot water minimum ${round(Math.min(...prediction.steps.map(s=>s.water)))} °C</p><p>${inlineOutlook} · ${round((prediction.horizon_end-prediction.generated_at)/3600)} h outlook</p>${prediction.dhw_deadline_shortfall_c>.5?`<p>06:00 full-charge target may be missed · predicted shortfall ${round(prediction.dhw_deadline_shortfall_c,1)} °C. Check Normal DHW settings and available capacity.</p>`:''}<details><summary>Prediction details</summary>${prediction.model?.air_limit?`<p data-air-limit>Compressor forecast limit ${round(prediction.model.air_limit.effective_max_hz)} Hz · ${prediction.model.air_limit.source==='Recent sustained space heating'?'recent sustained space heating':prediction.model.air_limit.calibrated?'calibrated evaporator relationship':'provisional; awaiting sustained evaporator-limit observations'}</p>`:''}<p>The learned model plans heating offsets and hot-water timing. NIBE regulates the actual compressor and heater operation. Estimates update from measured results.</p><p>Model cost ${round(prediction.model_cost,2)} SEK, on the source price basis. ${prediction.tomorrow_unavailable?'Tomorrow prices are unavailable; only known intervals are used.':''}</p></details>`:''}</section>`:''}<div class="facts"><div class="fact"><div class="label">Price now</div><div class="value">${round(current?.price,2)} <small>${escapeHTML(market?.currency||this.config.currency)}/kWh</small></div></div><div class="fact"><div class="label">Forecast change</div><div class="value">${current&&last?`${last.outdoor-current.outdoor>=0?'+':''}${round(last.outdoor-current.outdoor)}`:'—'} <small>°C</small></div></div><div class="fact"><div class="label">${this.config.demo?'Planned inline heat':'Inline heat now'}</div><div class="value">${round(this.config.demo?plan?.auxiliary_kwh:this._hass?.states?.['sensor.vp_power_internal_add_heat']?.state)} <small>${this.config.demo?'kWh':'kW'}</small></div></div></div>${this.planJournal(plan_journal)}<div class="plots"><section class="plot"><h2>Prices & schedule</h2>${this.chart('price')}</section>${this.indoorChart()}<section class="plot"><h2>Outdoor forecast</h2>${this.chart('weather')}</section></div><div class="zones">${(model?.zones||[{name:'Upstairs'},{name:'Downstairs'}]).map((z,i)=>`<div class="zone"><div class="label">${escapeHTML(z.name||`Climate ${i+1}`)}</div><strong>${round(this.config.demo?this._initial?.temps?.[i]:temperature(this._hass?.states?.[z.temperature_entity||(i===0?'sensor.ovanvaning_temperature':'sensor.nedervaning_temperature')]))} °C</strong><div class="label">${z.min_c!==undefined?`${round(z.min_c)}–${round(z.max_c)} °C model bounds`:''}</div>${steps.length?`<div class="label">Predicted ${round(Math.min(...steps.map(s=>s.temps[i])))}–${round(Math.max(...steps.map(s=>s.temps[i])))} °C</div>`:''}${!this.config.demo&&i===1?``:''}${this._telemetry?`<div class="label">Offset ${escapeHTML(this._hass?.states?.[`number.vp_heating_offset_climate_system_${i+1}`]?.state??this._telemetry.offsets?.[i]??'—')}</div>`:''}</div>`).join('')}</div>${steps.length?`<p class="water-reserve">Hot water ${round(this._initial?.water)} °C · lowest modeled ${round(Math.min(...steps.map(s=>s.water)))} °C · model minimum ${round(model.dhw.min_c)} °C</p>`:''}${steps.length?`<details><summary>Schedule · ${groups.length} blocks</summary><table class="schedule"><thead><tr><th>From</th><th>Until</th><th>Action</th><th>Inline</th></tr></thead><tbody>${groups.map(g=>`<tr><td>${clock(g.start,market.tz)}</td><td>${clock(g.end,market.tz)}</td><td>${g.action==='off'?'Coast':g.action==='dhw'?'DHW':'Heat'}${g.hz?` · ${g.hz} Hz`:''}</td><td>${g.inline_kw?`${g.inline_kw} kW`:'—'}</td></tr>`).join('')}</tbody></table></details>`:''}${!this.config.demo&&!controller?'<p>Install the NIBE F750 integration through HACS, then add it under Devices & services.</p>':''}<div class="controls"><span class="source">${last?`Known horizon to ${when(last.end,market.tz)}`:'Waiting for forecast data'}</span>${controller?`<button id="control">${active?'Pause control':'Resume control'}</button>`:''}${inlineHeaterToggle}<button id="refresh" ${this._busy?'disabled':''}>Refresh</button></div></div></ha-card>`;
      this.bindCharts();
      this.shadowRoot.getElementById('control')?.addEventListener('click',async()=>{try{await this._hass.callService(backend.id.split('.')[0],active?'turn_off':'turn_on',{entity_id:backend.id});}catch(e){this._error=e.message;this.render();}});
      this.shadowRoot.getElementById('inline-heater')?.addEventListener('click',async()=>{
        try{await this._hass.callService('switch',inlineHeaterOn?'turn_off':'turn_on',{entity_id:inlineHeater[0]});}
        catch(e){this._error=e.message;this.render();}
      });
      this.shadowRoot.getElementById('refresh')?.addEventListener('click',()=>{this.refresh(true);this.refreshIndoorHistory(true);});
      this.shadowRoot.querySelectorAll('[data-source]').forEach(e=>e.addEventListener('change',()=>{this[`_${e.dataset.source}`]=e.value;this.refresh(true);}));
    }
  }
  customElements.define('nibe-f750-smart-card',F750SmartCard);
  window.customCards=window.customCards||[];window.customCards.push({type:'nibe-f750-smart-card',name:'NIBE Smart Control',description:'Price/weather planning and optional HA control for F750 heating.'});
}

}
