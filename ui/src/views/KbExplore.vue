<template>
  <div style="display:grid; gap:12px; padding:16px;">
    <Banner v-model="bannerVisible" variant="warning" v-if="!apiBase">
      API base is not configured. Set VITE_API_BASE in .env.
    </Banner>

    <div style="display:flex; gap:8px; align-items:center;">
      <input v-model="kbId" placeholder="KB ID or name" />
      <input v-model="sourceFile" placeholder="Filter: source_file" />
      <button @click="loadFirstPage">Load</button>
    </div>

    <div v-if="columns.length" style="overflow:auto; border:1px solid #ddd; max-height:70vh;">
      <div style="display:flex; gap:8px; padding:8px; align-items:center; flex-wrap:wrap;">
        <label v-for="c in allColumns" :key="c" style="display:flex; gap:4px; align-items:center;">
          <input type="checkbox" :value="c" v-model="visibleColumns" /> {{ c.replaceAll('_',' ') }}
        </label>
        <span style="flex:1"></span>
        <button @click="exportCSV">Export CSV</button>
        <button @click="exportJSON">Export JSON</button>
      </div>
      <table style="width:100%; border-collapse:collapse;">
        <thead>
          <tr>
            <th v-for="c in columns" :key="c" style="text-align:left; border-bottom:1px solid #eee; padding:8px;">
              {{ c.replaceAll('_',' ') }}
            </th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(r, idx) in rows" :key="r.chunk_id || idx" @click="openDrawer(r)" style="cursor:pointer;">
            <td v-for="c in columns" :key="c" style="padding:8px; border-bottom:1px solid #f5f5f5;">
              {{ renderCell(r[c]) }}
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <div v-if="total > 0" style="display:flex; gap:8px; align-items:center;">
      <button :disabled="page<=1" @click="prevPage">Prev</button>
      <span>Page {{ page }} / {{ totalPages }}</span>
      <button :disabled="page>=totalPages" @click="nextPage">Next</button>
      <select v-model.number="pageSize" @change="reload">
        <option :value="20">20</option>
        <option :value="50">50</option>
        <option :value="100">100</option>
      </select>
    </div>

    <div v-if="drawer.open" style="position:fixed; top:0; right:0; width:420px; height:100%; background:#fff; border-left:1px solid #e5e7eb; box-shadow:-2px 0 6px rgba(0,0,0,0.06); padding:16px; overflow:auto;">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
        <strong>Chunk Details</strong>
        <button @click="drawer.open=false">×</button>
      </div>
      <div v-if="drawer.loading">Loading...</div>
      <div v-else>
        <div style="margin-bottom:8px;"><strong>ID:</strong> {{ drawer.data?.chunk_id }}</div>
        <div style="margin-bottom:8px;"><strong>Source:</strong> {{ drawer.data?.source_file }}</div>
        <div style="margin-bottom:8px;"><strong>Content:</strong><pre style="white-space:pre-wrap;">{{ drawer.data?.content }}</pre></div>
        <div style="margin-bottom:8px;"><strong>Metadata:</strong><pre style="white-space:pre-wrap;">{{ asJson(drawer.data?.metadata) }}</pre></div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue';
import Banner from '@/components/Banner.vue';
import { getContent, getChunkDetails } from '@/services/api';

const kbId = ref('');
const sourceFile = ref('');
const page = ref(1);
const pageSize = ref(50);
const rows = ref<any[]>([]);
const allColumns = ref<string[]>([]);
const visibleColumns = ref<string[]>([]);
const columns = computed(() => allColumns.value.filter(c => visibleColumns.value.includes(c)));
const total = ref(0);
const apiBase = import.meta.env.VITE_API_BASE as string | undefined;
const bannerVisible = ref<boolean>(!apiBase);

const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize.value)));

function renderCell(val: any) {
  if (Array.isArray(val)) return val.join(', ');
  if (typeof val === 'object' && val !== null) return JSON.stringify(val);
  return val ?? '';
}

async function fetchPage() {
  if (!kbId.value) return;
  const data = await getContent(kbId.value, page.value, pageSize.value, sourceFile.value || undefined);
  allColumns.value = data.columns || [];
  if (visibleColumns.value.length === 0) visibleColumns.value = [...allColumns.value];
  rows.value = data.rows || [];
  total.value = data.pagination?.total_chunks || 0;
}

function reload() { fetchPage(); }
function loadFirstPage() { page.value = 1; fetchPage(); }
function nextPage() { if (page.value < totalPages.value) { page.value += 1; fetchPage(); } }
function prevPage() { if (page.value > 1) { page.value -= 1; fetchPage(); } }

function exportCSV() {
  const cols = columns.value;
  const head = cols.join(',');
  const body = rows.value.map((r:any) => cols.map(c => JSON.stringify(r[c] ?? '')).join(',')).join('\n');
  const blob = new Blob([head + '\n' + body], { type: 'text/csv;charset=utf-8;' });
  const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = 'kb_chunks.csv'; a.click();
}

function exportJSON() {
  const cols = columns.value;
  const data = rows.value.map((r:any) => Object.fromEntries(cols.map(c => [c, r[c]])));
  const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
  const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = 'kb_chunks.json'; a.click();
}

const drawer = ref<{open:boolean,loading:boolean,data:any|null}>({ open:false, loading:false, data:null });
function asJson(obj:any){ try{return JSON.stringify(obj,null,2)}catch{return ''} }
async function openDrawer(row:any) {
  drawer.value.open = true; drawer.value.loading = true; drawer.value.data = null;
  try {
    const id = row.chunk_id; if (!id) throw new Error('Missing chunk_id');
    const data = await getChunkDetails(kbId.value, id);
    drawer.value.data = data;
  } catch (e) {
    drawer.value.data = { error: String(e) };
  } finally {
    drawer.value.loading = false;
  }
}
</script>
