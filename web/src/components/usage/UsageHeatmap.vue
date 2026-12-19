<script setup lang="ts">
import { tableColumns, vResponsiveColumns } from '../tables/responsive-columns';
import{computed}from'vue';import{AcornChart,AcornTable,AcornStack}from'@esconsulting-io/acorn-ui-vue';import type{ChartValue}from'@esconsulting-io/acorn-ui-vue';import{AcornText}from'../AcornTypography';import{usageHeatmapActivity,usageHeatmapLevel,type UsageHeatmapBucket}from'../../lib/usage-diagnostics';
const props=defineProps<{buckets:UsageHeatmapBucket[]}>();
const max=computed(()=>Math.max(0,...props.buckets.map(usageHeatmapActivity)));
const days=computed(()=>{
 const weekdayLabels=['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];
 const first=props.buckets[0];
 const firstLabelIndex=first?weekdayLabels.findIndex(label=>label.toLowerCase()===first.day_label.trim().slice(0,3).toLowerCase()):-1;
 const offset=first&&firstLabelIndex>=0?(firstLabelIndex-first.day_of_week+7)%7:0;
 const observed=new Map(props.buckets.map(bucket=>[bucket.day_of_week,bucket.day_label]));
 return Array.from({length:7},(_,day)=>({id:`day-${day}`,label:observed.get(day)??weekdayLabels[(offset+day)%7]}));
});
const chart=computed<ChartValue>(()=>{
 return{series:days.value.map(day=>({id:day.id,label:day.label})),data:Array.from({length:24},(_,hour)=>({id:`hour-${hour}`,label:`${String(hour).padStart(2,'0')}:00`,values:Object.fromEntries(days.value.map(day=>{const bucket=props.buckets.find(item=>item.day_of_week===Number(day.id.slice(4))&&item.hour_utc===hour);return[day.id,bucket?usageHeatmapLevel(bucket,max.value):0];}))}))};
});
</script>
<template><AcornStack><AcornText v-if="!buckets.length" size="sm"><p>Usage heatmap unavailable.</p></AcornText><template v-else><AcornText v-if="max===0" size="sm"><p>No hourly activity yet.</p></AcornText><AcornChart :value="chart" kind="heatmap" label="Usage activity by UTC day and hour" :config="{axes:'both',grid:'none',legend:'none',dataLabels:false,dataTable:'accessible'}" :number-format="{maximumFractionDigits:0}" locale="en-US" summary="Intensity combines requests, sub-agent calls and tool calls, scaled from zero to five"/><AcornTable><table v-responsive-columns="tableColumns.heatmap" aria-label="UTC usage heatmap"><thead><tr><th scope="col">Day</th><th scope="col" data-acorn-table-numeric>UTC hour</th><th v-for="label in ['Requests','Sub-agent calls','Tool calls','Active users','Intensity level']" :key="label" scope="col" data-acorn-table-numeric>{{label}}</th></tr></thead><tbody><tr v-for="bucket in buckets" :key="bucket.key"><th scope="row">{{bucket.day_label}}</th><td data-acorn-table-numeric>{{String(bucket.hour_utc).padStart(2,'0')}}:00</td><td data-acorn-table-numeric>{{bucket.requests}}</td><td data-acorn-table-numeric>{{bucket.sub_agent_calls}}</td><td data-acorn-table-numeric>{{bucket.tool_calls}}</td><td data-acorn-table-numeric>{{bucket.active_users}}</td><td data-acorn-table-numeric>{{usageHeatmapLevel(bucket,max)}}</td></tr></tbody></table></AcornTable></template></AcornStack></template>
