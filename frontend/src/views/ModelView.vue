<script setup>
import { computed, reactive, ref, watch } from "vue";
import { api } from "../api.js";
import { store, saveCfg, refresh } from "../store.js";
import { runJob } from "../job.js";
import PortingGuide from "../components/PortingGuide.vue";

const p = computed(() => store.project);
const donorBlend = computed(() => p.value.donor_blend[0]);
const tab = ref("kn5");

const kn5Path = ref("");
const acDir = ref("");
const compressedDds = ref(true);
const maxTexDim = ref(2048);
const bakeDetail = ref(false);
const applySpecsOnBuild = ref(true);

const picking = ref(false);
const uploading = ref(false);
const dragging = ref(false);
const inspecting = ref(false);
const inspectError = ref("");
const report = ref(null);
const matOverrides = reactive({});
const specsAppliedMsg = ref("");

const kn5FileName = computed(() => {
  if (!kn5Path.value) return "";
  return kn5Path.value.replace(/\\/g, "/").split("/").pop();
});

const SHADERS = [
  "bodywork2",
  "bodywork_chrome",
  "bodywork_carbon",
  "bodywork_plastic",
  "bodywork_carbon_cpit",
  "wheels_rim",
  "tyres",
  "wheels",
  "wheels_disc",
  "wheels_translucent",
  "grille_radiator",
  "grille_mesh_translucent",
  "dash_plastic",
  "dash_carbon",
  "gauges_backlit",
  "gauges_glass",
  "dashboard_glass",
  "display_lcd",
  "leds_emissive",
  "leds_steeringwheel",
  "openwheel_cockpit",
  "openwheel_cockpit_metal",
  "mechanical_metal",
  "mechanical_exhaust",
  "leather_interior",
  "vehicles_basic",
  "vehicles_basic_alcantara",
  "vehicles_basic_plastic",
  "vehicles_basic_chrome",
  "vehicles_basic_lights",
  "vehicles_basic_alphatest",
  "vehicles_basic_translucent",
  "light_lens_glassy",
  "glass",
  "glass_windscreen",
  "mirror",
  "hud_solid",
];

watch(() => p.value?.path, () => {
  const k = p.value?.cfg?.kn5 || {};
  kn5Path.value = k.source || "";
  acDir.value = k.ac_dir || "";
  compressedDds.value = typeof k.compressed_dds === "boolean" ? k.compressed_dds : true;
  maxTexDim.value = k.max_tex_dim || 2048;
  bakeDetail.value = typeof k.bake_detail === "boolean" ? k.bake_detail : false;
  report.value = null;
  inspectError.value = "";
  specsAppliedMsg.value = "";
  Object.keys(matOverrides).forEach(m => delete matOverrides[m]);
  Object.assign(matOverrides, k.overrides?.materials || {});
}, { immediate: true });

async function setUseModel(e) {
  p.value.cfg.model.use_model = e.target.checked;
  await saveCfg();
}

async function pickKn5File() {
  picking.value = true;
  inspectError.value = "";
  try {
    const res = await api("/api/pick", { kind: "kn5", initial_dir: kn5Path.value || "" });
    if (res.path) {
      kn5Path.value = res.path;
      await inspectKn5();
    }
  } catch (e) {
    inspectError.value = e.message;
  } finally {
    picking.value = false;
  }
}

async function pickAcFolder() {
  picking.value = true;
  inspectError.value = "";
  try {
    const res = await api("/api/pick", { kind: "dir", initial_dir: acDir.value || kn5Path.value || "" });
    if (res.path) {
      acDir.value = res.path;
      if (kn5Path.value) await inspectKn5();
    }
  } catch (e) {
    inspectError.value = e.message;
  } finally {
    picking.value = false;
  }
}

async function uploadKn5File(file) {
  if (!file) return;
  if (!file.name.toLowerCase().endsWith(".kn5")) {
    inspectError.value = "Please select a .kn5 file.";
    return;
  }
  uploading.value = true;
  inspectError.value = "";
  try {
    const url = `/api/upload?path=${encodeURIComponent(store.projectPath)}&name=${encodeURIComponent(file.name)}&kind=kn5`;
    const r = await fetch(url, { method: "POST", body: file });
    const data = await r.json();
    if (!r.ok) throw new Error(data.error || "Upload failed");
    kn5Path.value = data.saved;
    await inspectKn5();
  } catch (e) {
    inspectError.value = e.message;
  } finally {
    uploading.value = false;
  }
}

function onDragLeave(e) {
  if (!e.currentTarget.contains(e.relatedTarget)) dragging.value = false;
}

function onDropKn5(e) {
  dragging.value = false;
  const f = e.dataTransfer?.files?.[0];
  if (f) uploadKn5File(f);
}

async function clearAcFolder() {
  acDir.value = "";
  if (kn5Path.value) await inspectKn5();
}

async function inspectKn5() {
  if (!kn5Path.value.trim()) { inspectError.value = "Select a .kn5 file first."; return; }
  inspecting.value = true;
  inspectError.value = "";
  specsAppliedMsg.value = "";
  try {
    const res = await api("/api/kn5/inspect", { kn5: kn5Path.value.trim(), ac_dir: acDir.value.trim() || null });
    report.value = res;
    if (res.classification?.materials) {
      for (const m of res.classification.materials) {
        if (!(m.name in matOverrides)) matOverrides[m.name] = m.ams2_shader;
      }
    }
  } catch (e) {
    inspectError.value = e.message;
    report.value = null;
  } finally {
    inspecting.value = false;
  }
}

async function applySpecs() {
  specsAppliedMsg.value = "";
  try {
    const res = await api("/api/kn5/apply-specs", {
      path: store.projectPath,
      kn5: kn5Path.value.trim(),
      ac_dir: acDir.value.trim() || null,
    });
    specsAppliedMsg.value = "Applied: " + Object.keys(res.updated || {}).join(", ");
    await refresh();
  } catch (e) {
    alert(e.message);
  }
}

function collectOverrides() {
  const mats = {};
  if (report.value?.classification?.materials) {
    for (const m of report.value.classification.materials) {
      const chosen = matOverrides[m.name];
      if (chosen && chosen !== m.ams2_shader) mats[m.name] = chosen;
    }
  }
  return Object.keys(mats).length ? { materials: mats } : {};
}

async function buildDirectKn5() {
  if (!kn5Path.value.trim()) return;
  p.value.cfg.kn5 = {
    ...(p.value.cfg.kn5 || {}),
    source: kn5Path.value.trim(),
    ac_dir: acDir.value.trim(),
    mode: "direct",
    compressed_dds: compressedDds.value,
    max_tex_dim: Number(maxTexDim.value) || 2048,
    bake_detail: bakeDetail.value,
    overrides: collectOverrides(),
  };
  await saveCfg();
  runJob("import_kn5_direct", {
    kn5: kn5Path.value.trim(),
    ac_dir: acDir.value.trim() || null,
    compressed_dds: compressedDds.value,
    max_tex_dim: Number(maxTexDim.value) || 2048,
    bake_detail: bakeDetail.value,
    apply_specs: applySpecsOnBuild.value,
    overrides: collectOverrides(),
  });
}

async function exportKn5Blend() {
  if (!kn5Path.value.trim()) return;
  runJob("import_kn5_blend", {
    kn5: kn5Path.value.trim(),
    ac_dir: acDir.value.trim() || null,
    overrides: collectOverrides(),
  });
}
</script>

<template>
  <h1>3D model</h1>
  <div class="row" style="gap:8px; margin-bottom:14px">
    <button :class="tab === 'kn5' ? '' : 'ghost'" @click="tab = 'kn5'">Assetto Corsa .kn5 (Direct, no Blender)</button>
    <button :class="tab === 'blend' ? '' : 'ghost'" @click="tab = 'blend'">Blender (.blend)</button>
  </div>

  <!-- ==================== KN5 DIRECT WORKFLOW ==================== -->
  <template v-if="tab === 'kn5'">
    <p class="lead">Import an unencrypted Assetto Corsa <code>.kn5</code> directly into AMS 2 meshes, materials, and compressed DDS textures — no Blender required. High-poly meshes (&gt;65k vertices) are auto-split into extra <code>.vhf</code> nodes.</p>

    <div
      class="card"
      :style="dragging ? 'border-color:#e53935; background:rgba(229,57,53,0.08)' : ''"
      @dragover.prevent="dragging = true"
      @dragleave.prevent="onDragLeave"
      @drop.prevent="onDropKn5"
    >
      <div style="display:grid; gap:12px">
        <!-- File selector for .kn5 -->
        <div>
          <div style="margin-bottom:6px"><b>Assetto Corsa <code>.kn5</code> file</b></div>
          <div class="row" style="gap:10px; flex-wrap:wrap; align-items:center">
            <button @click="pickKn5File" :disabled="picking || uploading || inspecting">
              {{ picking ? "Opening dialog..." : (uploading ? "Loading file..." : (kn5Path ? "Change .kn5 file..." : "Select .kn5 file...")) }}
            </button>
            <span v-if="kn5Path" style="font-size:0.92em">
              <b>{{ kn5FileName }}</b>
              <span style="opacity:0.65; margin-left:6px; word-break:break-all">{{ kn5Path }}</span>
            </span>
            <span v-else class="status">No file selected — click the button or drag &amp; drop a <code>.kn5</code> file here.</span>
            <button v-if="kn5Path" class="ghost small" @click="kn5Path = ''; report = null; inspectError = ''">Clear</button>
          </div>
        </div>

        <!-- Optional folder selector for AC data/*.ini -->
        <div>
          <div style="margin-bottom:6px"><b>Optional AC car folder</b> <span style="opacity:0.7; font-size:0.9em">(for <code>data/*.ini</code>: lights, lods, specs — auto-detected next to the <code>.kn5</code> if left empty)</span></div>
          <div class="row" style="gap:10px; flex-wrap:wrap; align-items:center">
            <button class="ghost" @click="pickAcFolder" :disabled="picking || inspecting">
              {{ acDir ? "Change AC folder..." : "Select AC folder..." }}
            </button>
            <span v-if="acDir" style="font-size:0.9em; opacity:0.85; word-break:break-all">{{ acDir }}</span>
            <span v-else class="status">Auto-detect next to the selected <code>.kn5</code></span>
            <button v-if="acDir" class="ghost small" @click="clearAcFolder">Clear</button>
          </div>
        </div>

        <div class="row" style="gap:14px; flex-wrap:wrap; margin-top:2px">
          <label class="row" style="gap:6px"><input type="checkbox" v-model="compressedDds" /> Compress DDS (DXT1/DXT5)</label>
          <label class="row" style="gap:6px"><input type="checkbox" v-model="bakeDetail" /> Bake AC txDetail</label>
          <label class="row" style="gap:6px"><input type="checkbox" v-model="applySpecsOnBuild" /> Sync dimensions to Specs</label>
          <label class="row" style="gap:6px">
            Max texture:
            <select v-model.number="maxTexDim">
              <option :value="1024">1024 px</option>
              <option :value="2048">2048 px</option>
              <option :value="4096">4096 px</option>
              <option :value="0">Original</option>
            </select>
          </label>
        </div>

        <div class="row" style="gap:8px; margin-top:4px">
          <button class="ghost" @click="inspectKn5" :disabled="!kn5Path || inspecting">{{ inspecting ? "Inspecting..." : (report ? "Re-inspect .kn5" : "Inspect .kn5") }}</button>
          <button @click="buildDirectKn5" :disabled="!kn5Path || report?.encrypted || inspecting">Build directly from .kn5</button>
          <button class="ghost" @click="exportKn5Blend" :disabled="!kn5Path || report?.encrypted || inspecting">Export .kn5 to .blend</button>
          <span class="status"><span class="dot" :class="{ ok: p.meshes_built }"></span>{{ p.kn5_built ? "KN5 built" : (p.meshes_built ? "meshes built" : "not built") }}</span>
        </div>
        <div v-if="inspectError" style="color:#f66; font-size:0.92em">{{ inspectError }}</div>
      </div>
    </div>

    <!-- Encryption / Diagnostic card -->
    <div v-if="report" class="card">
      <div v-if="report.encrypted" style="border:1px solid #d44; background:rgba(220,50,50,0.12); padding:10px 12px; border-radius:6px">
        <b>Encrypted .kn5 detected (CSP protection) — cannot import</b>
        <ul style="margin:6px 0 0 18px">
          <li v-for="r in report.encryption.reasons" :key="r">{{ r }}</li>
        </ul>
      </div>

      <template v-else>
        <div class="row" style="justify-content:space-between; flex-wrap:wrap; gap:8px">
          <div>
            <b>{{ report.name }}.kn5</b> (v{{ report.version }}, {{ report.size_mb }} MB) —
            {{ report.total_tris.toLocaleString() }} tris · {{ report.meshes }} meshes · {{ report.materials }} materials · {{ report.textures }} textures ·
            <b>{{ report.classification.drive_side }}</b>
          </div>
          <button class="small" @click="applySpecs">Apply dimensions &amp; AC specs to Specs</button>
        </div>
        <div v-if="specsAppliedMsg" style="color:#6d8; margin-top:6px; font-size:0.9em">{{ specsAppliedMsg }}</div>

        <div class="row" style="gap:18px; flex-wrap:wrap; margin-top:10px; font-size:0.92em; opacity:0.9">
          <span v-if="report.classification.dimensions.wheelbase_m">Wheelbase: <b>{{ report.classification.dimensions.wheelbase_m }} m</b></span>
          <span v-if="report.classification.dimensions.track_front_m">Track F/R: <b>{{ report.classification.dimensions.track_front_m }} / {{ report.classification.dimensions.track_rear_m }} m</b></span>
          <span v-if="report.classification.dimensions.tyre_size_front">Tyres F/R: <b>{{ report.classification.dimensions.tyre_size_front }} / {{ report.classification.dimensions.tyre_size_rear || report.classification.dimensions.tyre_size_front }}</b></span>
          <span>Eye (AMS2): <code>{{ report.classification.eye_ams2.join(", ") }}</code></span>
          <span v-if="report.ac_data_found.length">AC data/: <code>{{ report.ac_data_found.join(", ") }}</code></span>
        </div>

        <div v-if="report.classification.warnings?.length" style="margin-top:8px; color:#ea4; font-size:0.9em">
          <div v-for="w in report.classification.warnings" :key="w">⚠ {{ w }}</div>
        </div>

        <details style="margin-top:12px" open>
          <summary style="cursor:pointer"><b>Detected roles ({{ Object.keys(report.classification.roles).length }}) &amp; lights</b></summary>
          <div style="display:grid; grid-template-columns:repeat(auto-fill, minmax(220px, 1fr)); gap:6px; margin-top:8px; font-size:0.86em">
            <div v-for="(info, role) in report.classification.roles" :key="role" style="padding:6px 8px; background:rgba(255,255,255,0.04); border-radius:4px">
              <b>{{ role }}</b>: {{ info.meshes }} meshes ({{ info.tris.toLocaleString() }} tris)
            </div>
          </div>
          <div v-if="Object.keys(report.classification.lights).length" style="margin-top:8px; font-size:0.86em">
            <b>Lights:</b>
            <span v-for="(nodes, lk) in report.classification.lights" :key="lk" style="margin-right:10px">
              <code>{{ lk }}</code> ({{ nodes.length }})
            </span>
          </div>
        </details>

        <details style="margin-top:12px">
          <summary style="cursor:pointer"><b>Material shader mapping ({{ report.classification.materials.length }} materials — click to override)</b></summary>
          <table style="width:100%; margin-top:8px; font-size:0.85em; border-collapse:collapse">
            <thead>
              <tr style="text-align:left; border-bottom:1px solid rgba(255,255,255,0.12)">
                <th style="padding:4px">AC Material</th>
                <th style="padding:4px">AC Shader</th>
                <th style="padding:4px">Roles</th>
                <th style="padding:4px">Tris</th>
                <th style="padding:4px">AMS 2 Shader</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="m in report.classification.materials" :key="m.id" style="border-bottom:1px solid rgba(255,255,255,0.05)">
                <td style="padding:4px"><code>{{ m.name }}</code></td>
                <td style="padding:4px; opacity:0.8">{{ m.ac_shader }}</td>
                <td style="padding:4px">{{ m.roles.join(", ") }}</td>
                <td style="padding:4px">{{ m.tris.toLocaleString() }}</td>
                <td style="padding:4px">
                  <select v-model="matOverrides[m.name]">
                    <option v-for="s in SHADERS" :key="s" :value="s">{{ s }}</option>
                  </select>
                </td>
              </tr>
            </tbody>
          </table>
        </details>
      </template>
    </div>
  </template>

  <!-- ==================== BLENDER WORKFLOW (ORIGINAL) ==================== -->
  <template v-else>
    <p class="lead">ams2kit exports the donor car to a Blender file so you can see exactly which parts to replace. Put your car into that file,
      keeping the donor's object names, then let ams2kit turn it back into game meshes.</p>
    <div class="card">
      <ol class="steps-howto">
        <li><b>Export the donor</b> to <code>model/donor_{{ p.donor?.key || "" }}.blend</code>.
          <div class="row" style="margin-top:8px">
            <button @click="runJob('export_blend')">{{ donorBlend ? "Export again" : "Export donor .blend" }}</button>
            <button v-if="donorBlend" class="ghost" @click="api('/api/open', { path: donorBlend, with: 'blender' })">Open in Blender</button>
          </div></li>
        <li><b>Model your car in it</b>: import your model, line its wheels up with the <code>WHEEL_*</code> markers, move your meshes into the
          <code>REPLACE_*</code> objects (or rename yours to match), assign the donor's material slots to your faces (paint, glass, lights, rims), and
          delete donor parts you don't want. The README text block inside the file explains the details.</li>
        <li><b>Save it as</b> <code>{{ p.cfg.model.blend }}</code> in the project folder, using that exact file name
          (not your car's name; ams2kit looks for this file).
          <span class="status" style="margin-left:8px"><span class="dot" :class="p.car_blend ? 'ok' : 'warn'"></span>{{ p.car_blend ? "found" : "not saved yet" }}</span></li>
        <li><b>Build the game meshes</b> from your file.
          <div class="row" style="margin-top:8px">
            <button :disabled="!p.car_blend" @click="runJob('build_meshes')">Build meshes</button>
            <span class="status"><span class="dot" :class="{ ok: p.meshes_built }"></span>{{ p.meshes_built ? "meshes built" : "not built" }}</span>
          </div></li>
      </ol>
    </div>
  </template>

  <div class="card row">
    <label class="row" style="gap:8px"><input type="checkbox" :checked="p.cfg.model.use_model" @change="setUseModel"> Use my model in the build</label>
    <span class="status">Untick to build with the donor's body (useful for a first physics test).</span>
    <button class="ghost small" @click="api('/api/open', { path: p.path + '/model' })">Open project folder</button>
  </div>
  <h2 class="section">Porting guide</h2>
  <p class="lead">What we learned porting real car models: the fit config, materials, wheels, lights, interior and how to check the result in game.</p>
  <div class="card"><PortingGuide /></div>
</template>
