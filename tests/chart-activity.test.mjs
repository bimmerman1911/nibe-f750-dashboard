import {test} from 'node:test';
import assert from 'node:assert/strict';
import {chartActivity,hourlyPower} from '../dist/nibe-f750-smart-card.js';
const t=Date.parse('2026-11-11T15:45:00Z');
test('sixteen minutes across three quarters remains 45 s, 900 s and 15 s',()=>{
  const rows=[{start:(t+855000)/1000,end:(t+1815000)/1000,action:'dhw',inline_kw:0}];
  assert.deepEqual([0,1,2].map(i=>chartActivity(rows,t+i*900000,t+(i+1)*900000).reduce((v,r)=>v+r.end-r.start,0)),[45000,900000,15000]);
});
test('normalised display accepts milliseconds and clips zoom boundaries',()=>{
  const a=chartActivity([{start:t,end:t+900000,action:'heat',inline_kw:1}],t+300000,t+600000);
  assert.deepEqual(a,[{start:t+300000,end:t+600000,action:'heat',inline_kw:1}]);
  assert.equal(chartActivity(undefined,t,t+900000),null);
});
test('invalid and overlapping activity cannot double-fill a price bar',()=>{
  const rows=[{start:t,end:t+60000,action:'dhw'}, {start:t+30000,end:t+90000,action:'heat'}, {start:NaN,end:t+60000,action:'dhw'}, {start:t,end:t+60000,action:'bad'}];
  const a=chartActivity(rows,t,t+900000);
  assert.equal(a.length,1);assert.equal(a[0].action,'dhw');
});

test('hourly power weights observed coverage and clips the current hour at now',()=>{
  const start=Date.parse('2026-11-11T15:00:00Z'),quarter=900000;
  const rows=[2,0,3,9].map((actual_kw,i)=>({
    start:start+i*quarter,end:start+(i+1)*quarter,actual_kw,
    covered_seconds:[900,300,900,900][i],predicted_kw:[1,3,2,2][i],
  }));
  const [hour]=hourlyPower(rows,start+2*quarter+300000);
  assert.deepEqual(hour.actual,{start,end:start+2*quarter+300000,kw:1.8});
  assert.deepEqual(hour.predicted,{start,end:start+4*quarter,kw:2});
});

test('hourly forecast weights partial intervals and leaves missing hours blank',()=>{
  const start=Date.parse('2026-11-11T15:00:00Z'),quarter=900000,hour=4*quarter;
  const rows=[
    {start,end:start+quarter,predicted_kw:1,powerInterval:{start:start+600000,end:start+quarter,duration:300000}},
    {start:start+quarter,end:start+2*quarter,predicted_kw:3},
    {start:start+2*hour,end:start+2*hour+quarter,predicted_kw:0},
  ];
  assert.deepEqual(hourlyPower(rows,start+600000),[
    {start,end:start+hour,predicted:{start:start+600000,end:start+2*quarter,kw:2.5}},
    {start:start+2*hour,end:start+3*hour,predicted:{start:start+2*hour,end:start+2*hour+quarter,kw:0}},
  ]);
});
