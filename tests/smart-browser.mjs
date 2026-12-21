import {createRequire} from 'node:module';
import assert from 'node:assert/strict';
const {chromium}=createRequire(import.meta.url)('playwright');
const browser=await chromium.launch({headless:true,args:['--no-sandbox'],...(process.env.CHROMIUM_PATH?{executablePath:process.env.CHROMIUM_PATH}:{})});
try {
  const page=await browser.newPage({viewport:{width:1280,height:1200}}),errors=[];
  page.on('pageerror',e=>errors.push(e.message));
  await page.goto(`${process.env.PREVIEW_URL||'http://127.0.0.1:8080'}/demo/smart.html`);
  const card=page.locator('nibe-f750-smart-card');
  // The card's ResizeObserver replaces the shadow DOM on a width change.
  // Let that render finish before querying controls at the new viewport.
  const resize=async(width,height)=>{
    await page.setViewportSize({width,height});
    await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
  };
  await page.waitForFunction(()=>document.querySelector('nibe-f750-smart-card')._plan?.status==='preview');
  assert.equal(await page.evaluate(()=>!!customElements.get('nibe-f750-card')),true);
  assert.equal(await page.evaluate(()=>performance.getEntriesByType('resource').some(r=>r.name.endsWith('/dist/nibe-f750-smart-card.js'))),false);
  assert.equal(await card.getByText('Plan limits',{exact:true}).count(),0);
  assert.equal(await card.getByText('Sources & assumptions',{exact:true}).count(),0);
  assert.equal(await card.getByRole('img').count(),3);
  assert.match(await card.locator('.badge').textContent(),/Demo.*preview/);
  assert.equal(await card.getByRole('button',{name:'Refresh',exact:true}).count(),1);
  assert.equal(await card.getByText(/^Known horizon to/).count(),0);
  assert.equal(await card.evaluate(c=>c._plan.auxiliary_kwh),0);
  // The keyboard, pointer and touch gesture controls are independent for each chart.
  const prices=card.locator('[data-chart="price"]'),weatherChart=card.locator('[data-chart="weather"]');
  for(const graph of [prices,weatherChart,card.locator('[data-chart="indoor"]')]){
    assert.deepEqual(await graph.getByRole('button').allTextContents(),['Reset']);
    const reset=await graph.getByRole('button',{name:'Reset',exact:true}).boundingBox();
    const heading=await graph.getByRole('heading').boundingBox();
    const plot=await graph.locator('svg').boundingBox();
    assert.ok(reset.x>heading.x&&reset.y+reset.height<=plot.y);
  }
  await prices.locator('svg').focus();
  await page.keyboard.press('+');
  assert.equal(await prices.locator('.chart-span').textContent(),'12 h');
  assert.equal(await weatherChart.locator('.chart-span').textContent(),'24 h');
  await prices.getByRole('button',{name:'Reset',exact:true}).click();
  await prices.locator('svg').click({position:{x:500,y:70}});
  assert.match(await prices.locator('.chart-inspector').textContent(),/Price .*SEK\/kWh/);
  await prices.locator('summary').click();
  await prices.getByLabel('Predicted kW',{exact:true}).uncheck();
  assert.equal(await prices.locator('[data-series="predicted"]').isVisible(),false);
  await prices.getByLabel('Point labels',{exact:true}).check();
  assert.ok(await prices.locator('[data-point-label]').count()>0);
  await card.evaluate(c=>c.render()); // HA updates do not reset chart choices.
  assert.equal(await prices.getByLabel('Predicted kW',{exact:true}).isChecked(),false);
  await prices.getByRole('button',{name:'Reset',exact:true}).click();
  assert.equal(await prices.locator('.chart-span').textContent(),'24 h');
  await prices.getByLabel('Predicted kW',{exact:true}).check();
  await prices.getByLabel('Point labels',{exact:true}).uncheck();
  await prices.locator('summary').click();
  await weatherChart.locator('svg').focus();
  await page.keyboard.press('+');
  assert.equal(await weatherChart.locator('.chart-span').textContent(),'12 h');
  await weatherChart.locator('svg').focus();
  await page.keyboard.press('ArrowRight');
  assert.match(await weatherChart.locator('.chart-inspector').textContent(),/°C/);
  await page.keyboard.press('+');
  assert.equal(await weatherChart.locator('.chart-span').textContent(),'6 h');
  assert.equal(await weatherChart.locator('summary').count(),0);
  await weatherChart.getByRole('button',{name:'Reset',exact:true}).click();
  await page.screenshot({path:'docs/smart-desktop.png',fullPage:true});
  await resize(390,844);
  await page.waitForFunction(()=>document.querySelector('nibe-f750-smart-card').shadowRoot.querySelector('svg').viewBox.baseVal.width===320);
  // Two-finger pinch and horizontal drag on a portrait touchscreen.
  await prices.locator('svg').scrollIntoViewIfNeeded();
  const box=await prices.locator('svg').boundingBox();
  const cdp=await page.context().newCDPSession(page);
  await cdp.send('Emulation.setTouchEmulationEnabled',{enabled:true,maxTouchPoints:2});
  const touch=(x,id)=>({x:box.x+box.width*x,y:box.y+box.height*.5,id});
  await cdp.send('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:[touch(.35,1),touch(.65,2)]});
  await cdp.send('Input.dispatchTouchEvent',{type:'touchMove',touchPoints:[touch(.2,1),touch(.8,2)]});
  await cdp.send('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});
  assert.ok(await card.evaluate(c=>c._chartData.price.end-c._chartData.price.start)<24*3600000);
  const beforeDrag=await card.evaluate(c=>c._chartData.price.start);
  await cdp.send('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:[touch(.5,1)]});
  await cdp.send('Input.dispatchTouchEvent',{type:'touchMove',touchPoints:[touch(.7,1)]});
  await cdp.send('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});
  assert.ok(await card.evaluate(c=>c._chartData.price.start)<beforeDrag);
  assert.equal(await prices.locator('svg').evaluate(el=>getComputedStyle(el).touchAction),'pan-y');
  await prices.getByRole('button',{name:'Reset',exact:true}).click();
  await cdp.send('Emulation.setTouchEmulationEnabled',{enabled:false});
  await card.getByRole('button',{name:'Refresh'}).scrollIntoViewIfNeeded();
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
  await page.screenshot({path:'docs/smart-mobile.png',fullPage:true});
  await page.locator('#scenario').selectOption('cold');
  await page.waitForFunction(()=>document.querySelector('nibe-f750-smart-card')._plan?.status);
  await page.evaluate(()=>{
    const c=document.querySelector('nibe-f750-smart-card'),start=Math.floor(Date.now()/900000)*900000;
    const state=(value,unit)=>({state:String(value),attributes:{unit_of_measurement:unit}});
    window.smartCalls=[];
    const registry=[['sensor.room','40033'],['sensor.tank_top','40013'],['sensor.tank_control','40014'],['sensor.frequency','43136']].map(([entity_id,id])=>({entity_id,platform:'myuplink',device_id:'pump',unique_id:`pump-${id}`}));
    registry.push({entity_id:'weather.smhi_home',platform:'smhi'},{entity_id:'sensor.nordpool_kwh_se3_sek_3_10_025',platform:'nordpool',config_entry_id:'pool'});
    const prices=Array.from({length:80},(_,i)=>({start:new Date(start+i*900000).toISOString(),end:new Date(start+(i+1)*900000).toISOString(),value:i<20?.4:1.3}));
    const weather=Array.from({length:26},(_,i)=>({datetime:new Date(start-3600000+i*3600000).toISOString(),temperature:2+i*.1}));
    window.smartHass={config:{time_zone:'Europe/Stockholm'},states:{'weather.smhi_home':{state:'cloudy',attributes:{temperature_unit:'°C',temperature:2}},'sensor.nordpool_kwh_se3_sek_3_10_025':{state:'.4',attributes:{unit_of_measurement:'SEK/kWh',raw_today:prices,tomorrow_valid:false}},'sensor.room':state(20.1,'°C'),'sensor.ovanvaning_temperature':state(20.1,'°C'),'sensor.nedervaning_temperature':state(20.1,'°C'),'sensor.tank_top':state(49,'°C'),'sensor.tank_control':state(49,'°C'),'sensor.frequency':state(0,'Hz'),'input_number.set_temp_c1':state(20,'°C'),'input_number.set_temp_c2':state(20,'°C'),'number.vp_heating_offset_climate_system_1':state(1,''),'number.vp_heating_offset_climate_system_2':state(0,'')},callWS:async request=>{
      window.smartCalls.push(request);
      if(request.type==='config/entity_registry/list')return registry;
      if(request.type==='config/device_registry/list')return [{id:'pump',name:'F750',model:'F750'}];
      if(request.type==='call_service'&&request.domain==='weather'&&request.service==='get_forecasts')return {response:{'weather.smhi_home':{forecast:weather}}};
      throw Error('Unexpected service or data request');
    }};
    c.hass=window.smartHass;c.setConfig({type:'custom:nibe-f750-smart-card',model:window.smartDemo.model});
  });
  await page.waitForFunction(()=>document.querySelector('nibe-f750-smart-card')._plan?.status==='coupled');
  assert.equal(await card.locator('.badge').textContent(),'Not running');
  assert.equal(await card.getByText('Set up live trial control',{exact:true}).count(),0);
  assert.equal(await card.evaluate(c=>c._plan.steps.length),0);
  assert.equal(await card.getByText(/Demand limited by C1|C2 demand/i).count(),0);
  assert.equal(await card.getByRole('img').count(),3);
  assert.equal(await card.evaluate(c=>c._weather),'weather.smhi_home');
  assert.equal(await card.evaluate(c=>c._price),'sensor.nordpool_kwh_se3_sek_3_10_025');
  assert.ok(await page.evaluate(()=>window.smartCalls.filter(r=>r.type==='call_service').every(r=>r.domain==='weather')));
  await page.evaluate(()=>document.querySelector('nibe-f750-smart-card').setConfig({type:'custom:nibe-f750-smart-card'}));
  await page.waitForFunction(()=>!document.querySelector('nibe-f750-smart-card')._busy&&!!document.querySelector('nibe-f750-smart-card')._market);
  assert.deepEqual(await card.evaluate(c=>c._initial.temps),[20.1,20.1]);
  await page.evaluate(()=>{window.smartHass.callWS=async()=>{throw Error('Forecast connection lost');};});
  await card.getByRole('button',{name:'Refresh'}).click();
  await card.getByText('Forecast connection lost',{exact:true}).waitFor();
  assert.equal(await card.evaluate(c=>c._plan),null);
  // The independent price/history chart remains available during weather failure.
  assert.equal(await card.getByRole('img').count(),2);
  assert.deepEqual(await card.locator('.facts > .fact > .label:first-child').allTextContents(),['Estimated cost today','Upstairs','Downstairs']);
  assert.deepEqual(await card.locator('.facts .zone strong').allTextContents(),['20.1 °C','20.1 °C']);
  assert.equal(await card.locator('.zone').count(),2);
  for(const label of ['Forecast change','Inline heat now'])assert.equal(await card.getByText(label,{exact:true}).count(),0);
  await page.evaluate(()=>{
    const c=document.querySelector('nibe-f750-smart-card');
    window.controlCalls=[];
    window.smartHass.callService=async(...args)=>window.controlCalls.push(args);
    window.smartHass.states['input_boolean.nibe_smart_control_enabled']={state:'off',attributes:{}};
    c.hass=window.smartHass;c.render();
  });
  await card.getByRole('button',{name:'Resume control'}).click();
  assert.deepEqual(await page.evaluate(()=>window.controlCalls),[['input_boolean','turn_on',{entity_id:'input_boolean.nibe_smart_control_enabled'}]]);
  await page.evaluate(()=>{const c=document.querySelector('nibe-f750-smart-card');window.smartHass.states['input_boolean.nibe_smart_control_enabled']={state:'on',attributes:{}};window.smartHass.states['sensor.nibe_smart_control_status']={state:'Starting',attributes:{}};c.hass=window.smartHass;c.render();});
  assert.equal(await card.locator('.badge').textContent(),'Starting');
  await page.evaluate(()=>{window.smartHass.states['sensor.nibe_smart_control_status']={state:'Running',attributes:{}};document.querySelector('nibe-f750-smart-card').hass=window.smartHass;});
  assert.equal(await card.locator('.badge').textContent(),'Running');
  assert.equal(await card.getByText(/trial/i).count(),0);
  await card.getByRole('button',{name:'Pause control'}).click();
  assert.equal(await page.evaluate(()=>window.controlCalls[1][1]),'turn_off');
  await page.evaluate(()=>{
    window.smartHass.states['switch.renamed_nibe_inline_requests']={state:'on',attributes:{nibe_inline_requests:true}};
    window.smartHass.states['switch.renamed_nibe_space_heating']={state:'on',attributes:{nibe_space_heating:true}};
    window.smartHass.states['switch.nibe_smart_control']={entity_id:'switch.nibe_smart_control',state:'on',attributes:{controller_domain:'nibe_f750',status:'Running'}};
    document.querySelector('nibe-f750-smart-card').hass=window.smartHass;
  });
  assert.equal(await card.locator('.badge').textContent(),'Running');
  await card.getByRole('button',{name:'Pause control'}).click();
  assert.deepEqual(await page.evaluate(()=>window.controlCalls.at(-1)),['switch','turn_off',{entity_id:'switch.nibe_smart_control'}]);
  const inlineToggle=card.getByRole('switch',{name:'Inline heater'});
  const footer=card.locator('.controls');
  assert.equal(await footer.getByText(/Known horizon to|Waiting for forecast data/).count(),0);
  await resize(1280,1200);
  const controls=await footer.locator('button').evaluateAll(buttons=>buttons.map(button=>{
    const bounds=button.getBoundingClientRect();
    return {id:button.id,x:bounds.x,y:bounds.y,right:bounds.right,height:bounds.height};
  }));
  assert.deepEqual(controls.map(control=>control.id),['control','inline-heater','space-heating','refresh']);
  assert.ok(controls.every(control=>Math.abs(control.y-controls[0].y)<1&&Math.abs(control.height-controls[0].height)<1));
  assert.ok(Math.abs((controls[1].x-controls[0].right)-(controls[2].x-controls[1].right))<1);
  assert.ok(controls[1].x>controls[0].right&&controls[2].x>controls[1].right);
  assert.match(await inlineToggle.textContent(),/Allowed/);
  assert.equal(await inlineToggle.getAttribute('aria-checked'),'true');
  await inlineToggle.click();
  assert.deepEqual(await page.evaluate(()=>window.controlCalls.at(-1)),['switch','turn_off',{entity_id:'switch.renamed_nibe_inline_requests'}]);
  await page.evaluate(()=>{
    window.smartHass.states['switch.renamed_nibe_inline_requests'].state='off';
    document.querySelector('nibe-f750-smart-card').hass=window.smartHass;
  });
  assert.match(await inlineToggle.textContent(),/Blocked/);
  assert.equal(await inlineToggle.getAttribute('aria-checked'),'false');
  // Permission is off, but a missing myUplink reading cannot prove closure.
  const reportCap=cap=>page.evaluate(value=>{
    window.smartHass.states['switch.nibe_smart_control'].attributes.control={inline_heat:value};
    document.querySelector('nibe-f750-smart-card').hass=window.smartHass;
  },cap);
  await reportCap({state:'Unavailable',restore_pending:true,cap_available:false});
  assert.equal(await card.getByText(/may still allow extra heat/).count(),1);
  await reportCap({state:'Awaiting 0 kW confirmation',restore_pending:true,cap_available:true});
  assert.equal(await card.getByText(/confirm the 0 kW inline heater limit/).count(),1);
  await reportCap({state:'Blocked'});
  assert.equal(await card.getByText(/0 kW inline heater limit|may still allow extra heat/).count(),0);
  await inlineToggle.click();
  assert.deepEqual(await page.evaluate(()=>window.controlCalls.at(-1)),['switch','turn_on',{entity_id:'switch.renamed_nibe_inline_requests'}]);
  const heatingToggle=card.getByRole('switch',{name:'Space heating'});
  assert.equal(await heatingToggle.getAttribute('aria-checked'),'true');
  await heatingToggle.click();
  assert.deepEqual(await page.evaluate(()=>window.controlCalls.at(-1)),['switch','turn_off',{entity_id:'switch.renamed_nibe_space_heating'}]);
  await page.evaluate(()=>{
    window.smartHass.states['switch.renamed_nibe_space_heating'].state='off';
    document.querySelector('nibe-f750-smart-card').hass=window.smartHass;
  });
  assert.equal(await heatingToggle.getAttribute('aria-checked'),'false');
  await resize(390,844);
  const [heaterBounds,heatingBounds]=await footer.evaluate(element=>
    ['inline-heater','space-heating'].map(id=>element.querySelector('#'+id).getBoundingClientRect().toJSON()));
  assert.equal(heaterBounds.y,heatingBounds.y);
  assert.ok(heaterBounds.x+heaterBounds.width<heatingBounds.x);
  await heatingToggle.click();
  assert.deepEqual(await page.evaluate(()=>window.controlCalls.at(-1)),['switch','turn_on',{entity_id:'switch.renamed_nibe_space_heating'}]);
  await page.evaluate(()=>{window.smartHass.states['switch.nibe_smart_control'].attributes.status='Legacy backend detected';document.querySelector('nibe-f750-smart-card').hass=window.smartHass;});
  assert.equal(await card.locator('.badge').textContent(),'Legacy backend detected');
  await page.evaluate(()=>{
    window.smartHass.states['sensor.nibe_heating_forecast']={state:'Recommendation available',attributes:{controller_domain:'nibe_f750',forecast:{status:'Recommendation available',message:'Build heating reserve',generated_at:Date.now()/1000,horizon_end:Date.now()/1000+86400,steps:[{room:20,water:48}],compressor_only:true,model_cost:12}}};
    document.querySelector('nibe-f750-smart-card').hass=window.smartHass;
  });
  assert.equal(await card.getByText('Build heating reserve',{exact:true}).count(),0);
  assert.equal(await card.getByRole('region',{name:'Plan journal'}).count(),0);
  const journal=card.getByRole('region',{name:'Plan journal'});
  await page.evaluate(()=>{
    const state=window.smartHass.states['sensor.nibe_heating_forecast'];
    const time=Date.parse('2026-11-04T12:00:00Z')/1000;
    state.attributes.plan_journal=[{time,text:'I’ll heat until 14:15.',narrated:false},
      {time:time-900,text:'Earlier <b>plan</b>',narrated:false}];
    document.querySelector('nibe-f750-smart-card').hass=window.smartHass;
  });
  assert.match(await journal.locator('.label').first().textContent(),/13:00.*Built-in summary/);
  const logo=journal.locator('.journal-logo');
  await page.waitForFunction(()=>document.querySelector('nibe-f750-smart-card').shadowRoot.querySelector('.journal-logo img')?.naturalWidth===1280);
  const logoBounds=await logo.boundingBox();
  const journalHeading=await journal.locator('.journal-heading').boundingBox();
  assert.ok(logoBounds.width>=48&&logoBounds.width<=66);
  assert.ok(Math.abs(logoBounds.x+logoBounds.width-journalHeading.x-journalHeading.width)<1);
  assert.ok(Math.abs(logoBounds.y-journalHeading.y)<1);
  assert.equal(await journal.getByText('Earlier plans',{exact:true}).count(),0);
  assert.equal(await journal.getByText('Earlier <b>plan</b>',{exact:true}).count(),0);
  await page.evaluate(()=>{
    const current=window.smartHass.states['sensor.nibe_heating_forecast'].attributes.plan_journal[0];
    Object.assign(current,{text:'My plan is to heat until 14:15.',narrated:true});
    document.querySelector('nibe-f750-smart-card').hass=window.smartHass;
  });
  assert.match(await journal.locator('.label').first().textContent(),/Local narration/);
  assert.equal(await journal.locator('[data-journal-summary]').textContent(),'My plan is to heat until 14:15.');
  assert.equal(await card.getByText(/Demand limited by C1|C2 demand/i).count(),0);
  await page.evaluate(()=>{
    const s=window.smartHass.states['switch.nibe_smart_control'];
    s.attributes.status='Running';s.attributes.control={mode:'Adaptive',reason:'Heating ahead of future demand and prices',target_c:20.4};
    s.attributes.targets=[20.4,20.4];s.attributes.learning={state:'Learning',windows:12,observed_hours:6,response_error_c:.04};
    document.querySelector('nibe-f750-smart-card').hass=window.smartHass;
  });
  assert.equal(await card.getByText('Adaptive control',{exact:true}).count(),0);
  assert.equal(await card.getByRole('heading',{name:'Heating outlook',exact:true}).count(),0);
  assert.equal(await card.locator('.decision,.prediction').count(),0);
  assert.equal(await card.getByText('Heating ahead of future demand and prices',{exact:true}).count(),0);
  assert.equal(await card.getByText(/Recommendations are recorded for validation/).count(),0);
  await page.clock.setFixedTime(new Date('2026-11-04T12:00:00Z'));
  await page.evaluate(()=>{
    const now=Date.now()/1000;
    const history=Array.from({length:96},(_,i)=>({start:now-43200+i*900,end:now-43200+(i+1)*900,price:.8+.5*Math.sin(i/8),inline_kw:i===4?.5:i===60?1:0,predicted_kw:i%24<12?1.3:0,actual_kw:i<48&&i!==12?(i%24<14?1.1:.15):null,action:i%24<12?'heat':'off'}));
    [1.2,0,1.2,1.2].forEach((actual_kw,i)=>Object.assign(history[i],{actual_kw,covered_seconds:900}));
    window.smartHass.states['sensor.nibe_electricity_history']={state:'Recording',attributes:{controller_domain:'nibe_f750',electricity:{updated_at:now,timezone:'Europe/Stockholm',history,week:[{date:'2026-11-02',actual:20,baseline:25,covered_hours:24},{date:'2026-11-03',actual:18,baseline:22,covered_hours:24},{date:'2026-11-04',actual:8,baseline:10,covered_hours:4},{date:'2026-11-05',actual:999,baseline:999,covered_hours:4}]}}};
    window.jointControl={mode:'Adaptive',reason:'Using stored warmth during expensive prices',target_c:20,room_min_c:18,room_max_c:20.5,offset_c1:4,command_not_before:now+600,dhw:'Normal'};
    window.jointControl.inline_heat={state:'Scheduled', start:now+3600};
    window.inlineEstimate={horizon_end:now+43200, windows:[
      {start:now+3600,end:now+4560,kw:6.5,estimated_kwh:.8},
      {start:now+7200,end:now+9060,kw:6.5,estimated_kwh:1.4},
    ]};
    window.smartHass.states['switch.nibe_smart_control'].attributes.control=window.jointControl;
    window.smartHass.states['select.vp_comfort_mode']={state:'Normal',attributes:{}};
    Object.assign(window.smartHass.states['sensor.nibe_heating_forecast'].attributes.forecast,{generated_at:now,horizon_end:now+86400,planner:'joint',model:{room_min_c:18,room_target_c:20,room_max_c:20.5},steps:[{start:now,end:now+900,compressor_kw:1,inline_kw:0,price:1,outdoor:5,action:'heat',dhw_mode:'Normal',offset:4,room:20,water:49},{start:now+70*900-43200,end:now+71*900-43200,compressor_kw:1,inline_kw:2,price:1,outdoor:5,action:'dhw',dhw_mode:'Normal',room:20,water:49}]});
    window.smartHass.states['sensor.nibe_heating_forecast'].attributes.forecast.inline_plan=window.inlineEstimate;
    window.smartHass.states['switch.renamed_nibe_inline_requests'].state='on';
    window.smartHass.states['sensor.nibe_electricity_history'].attributes.electricity.daily={
      start:now-13*3600,end:now+11*3600,smart_sek:13.9,default_sek:18.1,
      smart_partial:false,default_partial:false
    };
    const c=document.querySelector('nibe-f750-smart-card');c._error='';c.hass=window.smartHass;
  });
  const inspection=await card.evaluate(c=>{
    const start=Date.now()-43200000,readout=c.shadowRoot.querySelector('[data-chart="price"] .chart-inspector');
    return [start,start+900000].map(t=>{c.inspectChart('price',t);return readout.textContent;});
  });
  for(const text of inspection){
    assert.match(text,/Planned avg 1.3 kW/);
    assert.match(text,/Observed avg estimate 0.9 kW/);
  }
  assert.notEqual(inspection[0],inspection[1]); // Price and activity still follow the selected quarter.
  const costCard=card.locator('.cost-fact');
  assert.deepEqual(await costCard.locator('dt').allTextContents(),['Smart Control','Default']);
  assert.deepEqual(await costCard.locator('dd').allTextContents(),['13.90 kr','18.10 kr']);
  assert.equal(await costCard.locator('small').count(),0);
  await page.evaluate(()=>{
    const daily=window.smartHass.states['sensor.nibe_electricity_history'].attributes.electricity.daily;
    Object.assign(daily,{smart_kwh:12.345,default_kwh:12.345,comparison:{basis:'timing only'}});
    document.querySelector('nibe-f750-smart-card').hass=window.smartHass;
  });
  assert.deepEqual(await costCard.locator('small').allTextContents(),['12.3 kWh','12.3 kWh','Timing only']);
  await page.evaluate(()=>{
    const daily=window.smartHass.states['sensor.nibe_electricity_history'].attributes.electricity.daily;
    Object.assign(daily,{smart_sek:14.1,smart_partial:true,default_sek:null,comparison:null});
    document.querySelector('nibe-f750-smart-card').hass=window.smartHass;
  });
  assert.equal(await costCard.getByText('Partial',{exact:true}).count(),1);
  assert.match(await costCard.locator('dd').first().textContent(),/^14\.10 kr/);
  assert.equal(await costCard.locator('dd').last().textContent(),'—');
  for(const reason of ['Incomplete history','Incomplete plan','Waiting for Default']){
    await page.evaluate(reason=>{
      window.smartHass.states['sensor.nibe_electricity_history'].attributes.electricity.daily.comparison_reason=reason;
      document.querySelector('nibe-f750-smart-card').hass=window.smartHass;
    },reason);
    assert.equal(await costCard.locator('dd').last().locator('small').textContent(),reason);
  }
  await page.evaluate(()=>{
    const daily=window.smartHass.states['sensor.nibe_electricity_history'].attributes.electricity.daily;
    Object.assign(daily,{smart_partial:false,default_sek:14.5,comparison_reason:null});
    document.querySelector('nibe-f750-smart-card').hass=window.smartHass;
  });
  assert.equal(await costCard.locator('dd').last().textContent(),'14.50 kr12.3 kWh');
  await page.evaluate(()=>{
    const daily=window.smartHass.states['sensor.nibe_electricity_history'].attributes.electricity.daily;
    Object.assign(daily,{recorded_sek:5.1,projected_sek:9,default_raw_sek:15,
      comparison:{basis:'matched heat',volume_sek:-.7,reserve_sek:.2}});
    document.querySelector('nibe-f750-smart-card').hass=window.smartHass;
  });
  const costDetails=costCard.locator('.cost-details');
  assert.equal(await costDetails.evaluate(e=>e.open),false);
  await costDetails.locator('summary').click();
  assert.deepEqual(await costDetails.locator('span').allTextContents(),
    ['So far 5.10 kr','Remaining 9.00 kr','Fixed curve 15.00 kr','Heat quantity -0.70 kr','Midnight reserve +0.20 kr']);
  await costDetails.locator('summary').click();
  assert.doesNotMatch(await costCard.textContent(),/Until |less|more|saving/i);
  assert.equal(await card.locator('.weekly-costs').count(),0);
  await page.evaluate(()=>{
    const c=document.querySelector('nibe-f750-smart-card');
    const forecast=window.smartHass.states['sensor.nibe_heating_forecast'].attributes.forecast;
    forecast.steps.slice(0,2).forEach((s,i)=>{
      s.outdoor+=i;
      s.outdoor_raw=s.outdoor+1.5;
    });
    Object.assign(c.chartState('weather'),{temperature:false,labels:true});
    c.render();c.inspectChart('weather',forecast.steps[0].start*1000);
  });
  assert.equal(await weatherChart.locator('[data-series="weatherRaw"],[data-point-label],summary').count(),0);
  assert.ok(await weatherChart.locator('[data-series="temperature"]').isVisible());
  assert.match(await weatherChart.locator('.chart-inspector').textContent(),/ · 5 °C$/);
  const weatherPaths=await card.evaluate(c=>{
    const forecast=c.forecastAttributes().forecast,original=forecast.steps,now=Date.now()/1000;
    const rows=[5,4,3,3].map((outdoor,i)=>({
      start:now+i*900,end:now+(i+1)*900,outdoor_at:now+i*900+450,outdoor,
    }));
    const path=()=>{
      c.render();
      return c.shadowRoot.querySelector('[data-series="temperature"]').getAttribute('d');
    };
    forecast.steps=rows;
    const whole=path();
    const split=rows[1].start+120;
    forecast.steps=[rows[0],{...rows[1],end:split},{...rows[1],start:split},...rows.slice(2)];
    const subdivided=path();
    c.inspectChart('weather',(split+1)*1000);
    const inspection=c.shadowRoot.querySelector('[data-chart="weather"] .chart-inspector').textContent;
    forecast.steps=original;
    c.render();
    return {whole,subdivided,inspection};
  });
  assert.equal(weatherPaths.subdivided,weatherPaths.whole);
  assert.match(weatherPaths.inspection,/13:15–13:30 · 4 °C/);
  const basePower = await card.locator('[data-series="predicted"]').getAttribute('d');
  await page.evaluate(()=>{
    const now=Date.now()/1000;
    const forecast=window.smartHass.states['sensor.nibe_heating_forecast'].attributes.forecast;
    forecast.inline_plan={...window.inlineEstimate,activity:[{start:now+3600,end:now+3690,action:'heat',inline_kw:4}]};
    window.jointControl.inline_heat={state:'Blocked'};
    window.smartHass.states['switch.renamed_nibe_inline_requests'].state='off';
    document.querySelector('nibe-f750-smart-card').render();
  });
  assert.equal(await inlineToggle.getAttribute('aria-checked'),'false');
  assert.equal(await card.locator('rect[data-inline-estimate]').getAttribute('data-inline-seconds'),'90');
  assert.equal(await card.locator('rect[data-inline-estimate]').getAttribute('fill'),'#d59a58');
  assert.equal(await card.locator('[data-series="predicted"]').getAttribute('d'),basePower);
  await page.evaluate(()=>{
    window.jointControl.inline_heat={state:'Scheduled',start:window.inlineEstimate.windows[0].start};
    window.smartHass.states['switch.renamed_nibe_inline_requests'].state='on';
    window.smartHass.states['sensor.nibe_heating_forecast'].attributes.forecast.inline_plan=window.inlineEstimate;
    document.querySelector('nibe-f750-smart-card').render();
  });
  await page.evaluate(async()=>{
    const c=document.querySelector('nibe-f750-smart-card'),now=Date.now();
    window.smartHass.callApi=async(method,path)=>{
      if(method!=='GET'||!path.includes('history/period/')||!path.includes('sensor.ovanvaning_temperature,sensor.nedervaning_temperature'))throw Error('Unexpected history request');
      return ['sensor.ovanvaning_temperature','sensor.nedervaning_temperature'].map((id,i)=>[
        {entity_id:id,state:String(19+i*.2),attributes:{unit_of_measurement:'°C'},last_updated:new Date(now-43200000).toISOString()},
        {state:'unknown',last_changed:new Date(now-7200000).toISOString()},
        {state:String(19.5+i*.2),last_changed:new Date(now-3600000).toISOString()}
      ]);
    };
    c._indoorFetched=0;await c.refreshIndoorHistory(true);
    const p=window.smartHass.states['sensor.nibe_heating_forecast'].attributes.forecast;
    p.steps.forEach((s,i)=>Object.assign(s,{room1:20.1+i*.3,room2:19.3+i*.3}));c.render();
  });
  const indoor=card.locator('[data-chart="indoor"]');
  assert.equal(await card.locator('.indoor-temperatures').getByText(/Solid:|Dashed:/).count(),0);
  assert.equal(await indoor.locator('[data-temperature="observed"]').count(),2);
  assert.equal(await indoor.locator('[data-temperature="predicted"]').count(),2);
  assert.ok(await indoor.locator('path').evaluateAll(paths=>paths.every(p=>p.getAttribute('d').length>0)));
  assert.ok(await indoor.locator('[data-temperature="observed"]').first().evaluate(p=>(p.getAttribute('d').match(/M/g)||[]).length>=2));
  assert.deepEqual(await card.evaluate(c=>c._chartData.indoor.start-Date.now()),-43200000);
  assert.deepEqual(await card.evaluate(c=>c._chartData.indoor.end-Date.now()),43200000);
  await indoor.locator('svg').focus();
  await page.keyboard.press('+');
  assert.equal(await indoor.locator('.chart-span').textContent(),'12 h');
  await indoor.locator('.chart-options summary').click();
  await indoor.locator('[data-option="c2"]').uncheck();
  assert.ok(await indoor.locator('[data-series="c2"]').evaluateAll(paths=>paths.every(p=>p.style.display==='none')));
  await indoor.locator('[data-option="c2"]').check();
  await indoor.locator('[data-nav="reset"]').click();
  await page.evaluate(()=>{const c=document.querySelector('nibe-f750-smart-card'),f=window.smartHass.states['sensor.nibe_heating_forecast'].attributes.forecast;const t=f.generated_at;f.generated_at-=3600;c.render();window.restoreIndoorTime=t;});
  assert.ok(await indoor.locator('[data-temperature="predicted"]').evaluateAll(paths=>paths.every(p=>!p.getAttribute('d'))));
  await page.evaluate(()=>{window.smartHass.states['sensor.nibe_heating_forecast'].attributes.forecast.generated_at=window.restoreIndoorTime;document.querySelector('nibe-f750-smart-card').render();});
  assert.equal(await card.locator('[data-series="actual"]').count(),1);
  assert.equal(await card.locator('[data-series="predicted"]').count(),1);
  assert.equal(await card.getByText('Inline estimate',{exact:true}).count(),1);
  assert.equal(await card.locator('rect[data-inline-kw]').count(),2);
  assert.ok(await card.locator('rect[data-inline-kw]').evaluateAll(nodes=>nodes.every(n=>n.getAttribute('fill')==='#d59a58')));
  assert.match(await card.locator('rect[data-inline-kw="2"] title').textContent(),/Inline estimate 2 kW/);
  assert.ok(await card.locator('rect:not([data-inline-kw])').evaluateAll(nodes=>nodes.every(n=>n.getAttribute('fill')!=='#d59a58')));
  assert.equal(await card.locator('[data-plan-inactive]').count(),0);
  await card.evaluate(c=>{
    const now=Date.now();
    c._hass.states['weather.smhi_home'].attributes.forecast=[{temperature:5}];
    c.inspectChart('price',now+70*900000-43200000);
  });
  assert.match(await prices.locator('.chart-inspector').textContent(),/DHW/);
  const actualPath=await card.locator('[data-series="actual"]').getAttribute('d');
  assert.equal((actualPath.match(/M/g)||[]).length,2); // Missing quarter-hour breaks the line.
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
  assert.ok(await card.locator('[data-series="actual"]').evaluate(p=>p.getBBox().x+p.getBBox().width<=p.ownerSVGElement.viewBox.baseVal.width/2));
  await page.evaluate(()=>{
    window.smartHass.states['switch.nibe_smart_control'].attributes.control={...window.jointControl,mode:'Thermostat fallback',reason:'Hourly weather is unavailable; preserving configured comfort.'};
    document.querySelector('nibe-f750-smart-card').hass=window.smartHass;
  });
  assert.equal(await card.locator('.decision,.prediction').count(),0);
  assert.equal(await card.locator('[data-plan-inactive]').count(),1);
  assert.equal(await card.locator('[data-series="predicted"]').getAttribute('stroke-dasharray'),'4 4');
  assert.ok(await card.locator('rect[data-schedule="inactive"]').evaluateAll(nodes=>nodes.length>0&&nodes.every(n=>n.getAttribute('fill')==='#e1e9ed')));
  assert.match(await prices.locator('.chart-inspector').textContent(),/Schedule inactive/);
  await page.evaluate(()=>{
    window.smartHass.states['switch.nibe_smart_control'].attributes.control=window.jointControl;
    window.smartHass.states['switch.nibe_smart_control'].state='off';
    document.querySelector('nibe-f750-smart-card').hass=window.smartHass;
  });
  assert.equal(await card.locator('.badge').textContent(),'Paused');
  assert.equal(await card.locator('[data-plan-inactive]').count(),1);
  await page.evaluate(()=>{
    window.smartHass.states['switch.nibe_smart_control'].state='on';
    document.querySelector('nibe-f750-smart-card').hass=window.smartHass;
  });
  // A sixteen-minute charge spanning three quarters must not fill all bars.
  await page.evaluate(()=>{
    const now=Date.now()/1000,t=now+3600,from=t+855,to=t+1815;
    window.activityStart=t*1000;
    const activity=[{start:t,end:from,action:'off',inline_kw:0},{start:from,end:to,action:'dhw',inline_kw:0},{start:to,end:t+2700,action:'off',inline_kw:0}];
    const steps=Array.from({length:3},(_,i)=>({start:t+i*900,end:t+(i+1)*900,price:1,compressor_kw:.1,inline_kw:0,outdoor:5,room:20,water:49,action:'dhw',activity:activity.map(a=>({...a}))}));
    // Keep a current interval so this is a valid active forecast.
    steps.unshift({start:now,end:now+900,price:1,compressor_kw:0,inline_kw:0,outdoor:5,room:20,water:49,action:'off',activity:[{start:now,end:now+900,action:'off',inline_kw:0}]});
    const f=window.smartHass.states['sensor.nibe_heating_forecast'].attributes.forecast;f.steps=steps;f.generated_at=now+1;
    document.querySelector('nibe-f750-smart-card').hass=window.smartHass;
  });
  const ratios=await card.evaluate(c=>{
    return [...c.shadowRoot.querySelectorAll('[data-activity="dhw"]')].map(el=>{
      const base=c.shadowRoot.querySelector(`rect[data-start="${el.dataset.start}"]:not([data-activity])`);
      return Number(el.getAttribute('width'))/Number(base.getAttribute('width'));
    });
  });
  assert.equal(ratios.length,3);
  assert.ok(Math.abs(ratios[0]-.05)<1e-6);
  assert.ok(Math.abs(ratios[1]-1)<1e-6);
  assert.ok(Math.abs(ratios[2]-1/60)<1e-6);
  assert.deepEqual(await card.locator('[data-activity="dhw"]').evaluateAll(nodes=>nodes.map(n=>Math.round(Number(n.dataset.activitySeconds)))),[45,900,15]);
  await card.evaluate(c=>c.inspectChart('price',window.activityStart+1000));
  assert.match(await card.locator('[data-chart="price"] .chart-inspector').textContent(),/DHW 45 s/);
  const splitQuarter=await card.evaluate(c=>{
    const forecast=c.forecastAttributes().forecast;
    const t=Date.now()/1000+4*3600;
    const step=(start,end,action,compressor_kw)=>({
      start,end,price:1,compressor_kw,inline_kw:0,outdoor:5,
      action,activity:[{start,end,action,inline_kw:0}],
    });
    forecast.steps.push(step(t,t+120,'heat',1),step(t+120,t+900,'dhw',2));
    c.render();
    c.inspectChart('price',(t+60)*1000);
    return {
      segments:[...c.shadowRoot.querySelectorAll(`rect[data-start="${t*1000}"][data-activity]`)]
        .map(n=>[n.dataset.activity,Number(n.dataset.activitySeconds),n.getAttribute('fill')]),
      label:c.shadowRoot.querySelector('[data-chart="price"] .chart-inspector').textContent,
    };
  });
  assert.deepEqual(splitQuarter.segments,[['heat',120,'#a3c7b7'],['dhw',780,'#b0c7df']]);
  assert.match(splitQuarter.label,/Planned avg 1\.87 kW.*DHW 13 min · Heating 2 min/);
  await page.evaluate(()=>{window.smartHass.states['switch.nibe_smart_control'].state='off';document.querySelector('nibe-f750-smart-card').hass=window.smartHass;});
  assert.equal(await card.locator('[data-activity="dhw"]').count(),0);
  await page.evaluate(()=>{window.smartHass.states['switch.nibe_smart_control'].state='on';document.querySelector('nibe-f750-smart-card').hass=window.smartHass;});
  await page.evaluate(()=>{
    const c=document.querySelector('nibe-f750-smart-card'),f=window.smartHass.states['sensor.nibe_heating_forecast'].attributes.forecast,now=Date.now()/1000;
    f.generated_at=now;
    f.steps=Array.from({length:48},(_,i)=>({start:now+i*900,end:now+(i+1)*900,price:.8+.5*Math.sin((i+48)/8),outdoor:5+i*.02,room:20,water:49,action:i%24<12?'heat':'off',compressor_kw:i%24<12?1.3:0,inline_kw:0,room1:20.1+.25*Math.sin(i/10),room2:19.8+.18*Math.sin(i/12)}));
    c.render();
  });
  await page.screenshot({path:'docs/electricity-mobile.png',fullPage:true});
  await resize(1280,1200);
  await page.screenshot({path:'docs/electricity-desktop.png',fullPage:true});
  assert.deepEqual(errors,[]);
  console.log('PASS: Smart Control desktop/portrait, live HA discovery, read-only sources, forecast failure and cleared plans.');
} finally {await browser.close();}
