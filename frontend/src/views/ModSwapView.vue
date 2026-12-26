<script setup>
import { computed, nextTick, onMounted, reactive, ref, watch } from "vue";
import { api } from "../api.js";
import { job, runJob } from "../job.js";

const emit = defineEmits(["summary"]);

// Step 1: Source MOD selection (installed in AMS 2 OR external folder)
const sourceTab = ref("installed"); // "installed" | "vanilla" | "external"
const vanillaData = ref({ cars: [] });
const vanillaLoading = ref(false);
const vanillaFilter = ref("");
const selectedVanillaName = ref("");

// Live Shader Editor (.mtx) state
const shaderEditorOpen = ref(false);
const shaderEditorCar = ref(null);
const shaderLoading = ref(false);
const shaderSaving = ref(false);
const shaderError = ref("");
const shaderSaveMsg = ref("");
const shaderFilter = ref("");
const shaderList = ref([]);
const shaderCarDirs = ref([]);
const shaderDirty = ref(new Set());
const installedData = ref({ game_dir: null, cars: [], warnings: [] });
const installedLoading = ref(false);
const selectedInstalledCrd = ref("");

const extModDir = ref("");
const extModInfo = ref(null);
const selectedExtCrd = ref("");
const modLoading = ref(false);
const modError = ref("");
const modActionMsg = ref("");

// Step 2: Source Assetto Corsa .kn5
const kn5Path = ref("");
const acDir = ref("");
const skinChoice = ref("");
const liveryMode = ref("all"); // "all" | "custom"
const liveryCount = ref(1);
const liverySlots = ref([""]);
const kn5Report = ref(null);
const kn5Loading = ref(false);
const kn5Error = ref("");
const uploading = ref(false);
const dragging = ref(false);
const matOverrides = reactive({});
const hudOverrides = reactive({});

const HUD_ROLES = [
  { value: "", label: "Auto" },
  { value: "MOTEC", label: "MOTEC (Primary HUD)" },
  { value: "MIRROR_L", label: "MIRROR_L (Left Mirror)" },
  { value: "MIRROR_C", label: "MIRROR_C (Center / Rear Cam)" },
  { value: "MIRROR_R", label: "MIRROR_R (Right Mirror)" },
  { value: "STATIC", label: "STATIC (Emissive Only)" },
];

// Step 3: Target mode & 3D-only options
const targetMode = ref("replace"); // "replace" | "clone" (for installed mods); external always uses "export"
const cloneName = ref("");
const cloneDisplay = ref("");
const cloneClass = ref("");
const outDir = ref("");

// Pure vanilla clone (without replacing 3D or physics)
const vanillaCloneName = ref("");
const vanillaCloneDisplay = ref("");
const vanillaCloneClass = ref("");
const vanillaCloneResult = ref(null);

const alignWheels = ref(true);
const alignCockpitCam = ref(true);
const keepModTyres = ref(false);
const bakeDetail = ref(true);
const compressedDds = ref(true);
const generateLods = ref(false);
const maxTexDim = ref(4096);
const importAllSkins = ref(true);

const picking = ref(false);
const swapResult = ref(null);
const zipExporting = ref(false);
const zipResult = ref(null);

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

const filteredVanillaCars = computed(() => {
  const q = vanillaFilter.value.trim().toLowerCase();
  const list = vanillaData.value.cars || [];
  if (!q) return list.slice(0, 120);
  return list.filter(c =>
    `${c.display || ""} ${c.name || ""} ${c.cls || ""}`.toLowerCase().includes(q)
  ).slice(0, 120);
});

const selectedCar = computed(() => {
  if (sourceTab.value === "installed") {
    const cars = installedData.value.cars || [];
    return cars.find(c => c.crd_rel === selectedInstalledCrd.value) || null;
  }
  if (sourceTab.value === "vanilla") {
    const c = (vanillaData.value.cars || []).find(x => x.name === selectedVanillaName.value);
    if (!c) return null;
    return {
      source_kind: "vanilla",
      root_dir: installedData.value.game_dir || "",
      crd_rel: `vanilla:${c.name}`,
      name: c.name,
      display: c.display || c.name,
      cls: c.cls || "",
      car_dir_rel: "",
      render_model: `${c.name}.vhf`,
      meb_count: "Pak",
      can_align_wheels: true,
      has_mod_tyres: true,
      cockpit_bin_rel: "vanilla_cockpit",
      is_vanilla: true,
    };
  }
  const cars = extModInfo.value?.cars || [];
  return cars.find(c => c.crd_rel === selectedExtCrd.value) || cars[0] || null;
});

const isInstalledSource = computed(() => selectedCar.value?.source_kind === "installed");
const isVanillaSource = computed(() => selectedCar.value?.source_kind === "vanilla");
const effectiveMode = computed(() => {
  if (isVanillaSource.value) return "clone";
  return isInstalledSource.value ? targetMode.value : "export";
});

const kn5FileName = computed(() => {
  if (!kn5Path.value) return "";
  return kn5Path.value.replace(/\\/g, "/").split("/").pop();
});

const defaultOutDir = computed(() => {
  if (!extModInfo.value?.mod_dir) return "";
  const m = extModInfo.value.mod_dir.replace(/[\\/]+$/, "");
  const kn5Stem = kn5Report.value?.name
    ? kn5Report.value.name.toLowerCase().replace(/[^a-z0-9_]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 24)
    : "kn5_swap";
  return `${m}_${kn5Stem}`;
});

const effectiveOutDir = computed(() => outDir.value.trim() || defaultOutDir.value);

const canRun = computed(() => {
  if (!selectedCar.value || !kn5Report.value || kn5Report.value.encrypted) return false;
  if (job.running || modLoading.value || kn5Loading.value) return false;
  if (effectiveMode.value === "clone" && (!cloneName.value.trim() || !cloneDisplay.value.trim())) return false;
  return true;
});

watch(selectedCar, (car) => {
  if (car) {
    keepModTyres.value = !!car.has_mod_tyres;
    alignWheels.value = !!car.can_align_wheels;
    alignCockpitCam.value = !!car.cockpit_bin_rel;
    if (!cloneClass.value && car.cls) cloneClass.value = car.cls;
  }
});

watch(selectedVanillaName, (name) => {
  vanillaCloneResult.value = null;
  if (!name) {
    vanillaCloneName.value = "";
    vanillaCloneDisplay.value = "";
    vanillaCloneClass.value = "";
    return;
  }
  const c = (vanillaData.value.cars || []).find(x => x.name === name);
  const clean = name.toLowerCase().replace(/[^a-z0-9_]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 28);
  vanillaCloneName.value = `${clean || "vanilla"}_mod`;
  vanillaCloneDisplay.value = `${(c?.display || name).trim()} (Mod)`;
  vanillaCloneClass.value = c?.cls || "";
}, { immediate: true });

watch([selectedCar, kn5Report], () => {
  emit("summary", {
    modName: selectedCar.value?.user_mod_name || extModInfo.value?.mod_name || "",
    carName: selectedCar.value?.display || "",
    kn5Name: kn5FileName.value || "",
  });
  // Suggest clean default clone name & display name when both mod & KN5 are picked
  if (selectedCar.value && kn5Report.value && !kn5Report.value.encrypted) {
    const cleanKn5 = kn5Report.value.name.toLowerCase().replace(/[^a-z0-9_]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 20);
    if (!cloneName.value) cloneName.value = `${cleanKn5 || "kn5_car"}_mod`;
    if (!cloneDisplay.value) {
      const pretty = kn5Report.value.name.replace(/[_-]+/g, " ").replace(/\b\w/g, c => c.toUpperCase());
      cloneDisplay.value = pretty;
    }
    if (!cloneClass.value && selectedCar.value.cls) cloneClass.value = selectedCar.value.cls;
  }
});

// ---- Step 1 handlers ----
async function loadInstalledMods(keepSelection = true) {
  installedLoading.value = true;
  modError.value = "";
  try {
    const res = await api("/api/mods/installed");
    installedData.value = res;
    if (!keepSelection || !res.cars.some(c => c.crd_rel === selectedInstalledCrd.value)) {
      selectedInstalledCrd.value = res.cars[0]?.crd_rel || "";
    }
  } catch (e) {
    modError.value = e.message;
  } finally {
    installedLoading.value = false;
  }
}

async function exportCloneZip(modName) {
  if (!modName || zipExporting.value) return;
  picking.value = true;
  modError.value = "";
  zipResult.value = null;
  try {
    const pick = await api("/api/pick", {
      kind: "save_zip",
      initial_dir: zipResult.value?.zip_path || "",
      default_name: `${modName}_AMS2CM.zip`,
    });
    picking.value = false;
    if (!pick.path) return;
    zipExporting.value = true;
    const res = await api("/api/mod/export-zip", {
      mod_name: modName,
      out_zip_path: pick.path,
    });
    zipResult.value = res;
    modActionMsg.value = `Paquete AMS2CM .zip guardado en "${res.zip_path}" (${res.file_count} archivos, ${res.size_mb} MB).`;
  } catch (e) {
    modError.value = String(e?.message || e);
  } finally {
    picking.value = false;
    zipExporting.value = false;
  }
}

async function restoreInstalledCar(car) {
  if (!confirm(`¿Restaurar el 3D original de "${car.display}" y borrar los archivos kn5_* agregados?`)) return;
  modActionMsg.value = "";
  modError.value = "";
  try {
    const res = await api("/api/mod/restore", { root_dir: car.root_dir, car_dir_rel: car.car_dir_rel });
    modActionMsg.value = `3D original de "${car.display}" restaurado (${res.restored} archivos restaurados, ${res.removed} eliminados).`;
    swapResult.value = null;
    await loadInstalledMods(true);
  } catch (e) {
    modError.value = e.message;
  }
}

async function uninstallClonedCar(car) {
  if (!confirm(`¿Desinstalar completamente el vehículo clonado "${car.display}" (${car.user_mod_name}) de AMS 2?`)) return;
  modActionMsg.value = "";
  modError.value = "";
  try {
    const res = await api("/api/mod/uninstall-clone", { mod_name: car.user_mod_name });
    modActionMsg.value = `Clon "${car.display}" desinstalado (${res.removed_files} archivos y ${res.removed_dirs} carpetas eliminados).`;
    swapResult.value = null;
    await loadInstalledMods(false);
  } catch (e) {
    modError.value = e.message;
  }
}

async function pickExtModFolder() {
  picking.value = true;
  modError.value = "";
  try {
    const res = await api("/api/pick", { kind: "mod_dir", initial_dir: extModDir.value || "" });
    if (res.path) {
      extModDir.value = res.path;
      await inspectExtMod();
    }
  } catch (e) {
    modError.value = e.message;
  } finally {
    picking.value = false;
  }
}

async function inspectExtMod() {
  if (!extModDir.value.trim()) return;
  modLoading.value = true;
  modError.value = "";
  swapResult.value = null;
  try {
    const res = await api("/api/mod/inspect", { mod_dir: extModDir.value.trim() });
    // If user picked an installed mod subfolder inside AMS 2, seamlessly select it under Installed Mods!
    if (res.source_kind === "installed" && res.cars?.length) {
      await loadInstalledMods(true);
      sourceTab.value = "installed";
      selectedInstalledCrd.value = res.cars[0].crd_rel;
      modActionMsg.value = `Detectado como mod instalado en AMS 2 (${res.cars[0].display}). Podés elegir Reemplazar o Clonar abajo.`;
      return;
    }
    extModInfo.value = res;
    selectedExtCrd.value = res.cars?.[0]?.crd_rel || "";
  } catch (e) {
    extModInfo.value = null;
    selectedExtCrd.value = "";
    modError.value = e.message;
  } finally {
    modLoading.value = false;
  }
}

function clearExtMod() {
  extModDir.value = "";
  extModInfo.value = null;
  selectedExtCrd.value = "";
  modError.value = "";
  swapResult.value = null;
}

// ---- Step 2 handlers ----
async function pickKn5File() {
  picking.value = true;
  kn5Error.value = "";
  try {
    const res = await api("/api/pick", { kind: "kn5", initial_dir: kn5Path.value || "" });
    if (res.path) {
      kn5Path.value = res.path;
      cloneName.value = "";
      cloneDisplay.value = "";
      await inspectKn5();
    }
  } catch (e) {
    kn5Error.value = e.message;
  } finally {
    picking.value = false;
  }
}

async function pickAcFolder() {
  picking.value = true;
  kn5Error.value = "";
  try {
    const res = await api("/api/pick", { kind: "ac_dir", initial_dir: acDir.value || kn5Path.value || "" });
    if (res.path) {
      acDir.value = res.path;
      if (kn5Path.value) await inspectKn5();
    }
  } catch (e) {
    kn5Error.value = e.message;
  } finally {
    picking.value = false;
  }
}

async function clearAcFolder() {
  acDir.value = "";
  if (kn5Path.value) await inspectKn5();
}

async function uploadKn5File(file) {
  if (!file) return;
  if (!file.name.toLowerCase().endsWith(".kn5")) {
    kn5Error.value = "Seleccioná un archivo con extensión .kn5.";
    return;
  }
  uploading.value = true;
  kn5Error.value = "";
  try {
    const url = `/api/upload?name=${encodeURIComponent(file.name)}&kind=kn5`;
    const r = await fetch(url, { method: "POST", body: file });
    const data = await r.json();
    if (!r.ok) throw new Error(data.error || "Error al cargar archivo");
    kn5Path.value = data.saved;
    cloneName.value = "";
    cloneDisplay.value = "";
    await inspectKn5();
  } catch (e) {
    kn5Error.value = e.message;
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

async function inspectKn5() {
  if (!kn5Path.value.trim()) return;
  kn5Loading.value = true;
  kn5Error.value = "";
  swapResult.value = null;
  try {
    const res = await api("/api/kn5/inspect", {
      kn5: kn5Path.value.trim(),
      ac_dir: acDir.value.trim() || null,
    });
    kn5Report.value = res;
    Object.keys(matOverrides).forEach(k => delete matOverrides[k]);
    if (res.classification?.materials) {
      for (const m of res.classification.materials) {
        matOverrides[m.name] = m.ams2_shader;
      }
    }
    Object.keys(hudOverrides).forEach(k => delete hudOverrides[k]);
    if (res.classification?.hud_candidates) {
      for (const c of res.classification.hud_candidates) {
        hudOverrides[c.node_name] = c.override || "";
      }
    }
    const skins = res.skins || [];
    const bestSkin = skins.find(s => s.overrides?.length) || skins[0] || null;
    skinChoice.value = bestSkin ? bestSkin.path : "";
    liveryMode.value = "all";
    const initCnt = skins.length ? Math.min(skins.length, 6) : 1;
    liveryCount.value = initCnt;
    liverySlots.value = skins.length
      ? Array.from({ length: initCnt }, (_, i) => skins[i % skins.length].path)
      : [""];
  } catch (e) {
    kn5Report.value = null;
    kn5Error.value = e.message;
  } finally {
    kn5Loading.value = false;
  }
}

function clearKn5() {
  kn5Path.value = "";
  kn5Report.value = null;
  kn5Error.value = "";
  skinChoice.value = "";
  liveryMode.value = "all";
  liveryCount.value = 1;
  liverySlots.value = [""];
  cloneName.value = "";
  cloneDisplay.value = "";
  swapResult.value = null;
}

function skinByPath(path) {
  if (!path) return null;
  return (kn5Report.value?.skins || []).find(s => s.path === path) || null;
}

function skinPreviewUrl(path) {
  const s = skinByPath(path);
  return s?.preview ? `/api/kn5/skin-preview?path=${encodeURIComponent(s.preview)}` : "";
}

function syncLiverySlotsToCount(newCount) {
  const n = Math.max(1, Math.min(64, Number(newCount) || 1));
  if (liveryCount.value !== n) liveryCount.value = n;
  const cur = [...liverySlots.value];
  const skins = kn5Report.value?.skins || [];
  if (cur.length < n) {
    const used = new Set(cur.filter(Boolean));
    while (cur.length < n) {
      const unused = skins.find(s => !used.has(s.path));
      let nextPath = "";
      if (unused) {
        nextPath = unused.path;
        used.add(nextPath);
      } else if (skins.length) {
        nextPath = skins[cur.length % skins.length].path;
      }
      cur.push(nextPath);
    }
  } else if (cur.length > n) {
    cur.length = n;
  }
  liverySlots.value = cur;
}

function fillSlotsSequentially(countOverride = null) {
  const skins = kn5Report.value?.skins || [];
  if (countOverride !== null) {
    liveryCount.value = Math.max(1, Math.min(64, Number(countOverride) || 1));
  }
  const n = Math.max(1, Math.min(64, Number(liveryCount.value) || 1));
  liverySlots.value = Array.from({ length: n }, (_, i) => (skins.length ? skins[i % skins.length].path : ""));
}

function moveSlot(idx, delta) {
  const target = idx + delta;
  if (target < 0 || target >= liverySlots.value.length) return;
  const arr = [...liverySlots.value];
  [arr[idx], arr[target]] = [arr[target], arr[idx]];
  liverySlots.value = arr;
}

function removeSlot(idx) {
  if (liverySlots.value.length <= 1) return;
  const arr = [...liverySlots.value];
  arr.splice(idx, 1);
  liverySlots.value = arr;
  liveryCount.value = arr.length;
}

function addSlot() {
  syncLiverySlotsToCount(liveryCount.value + 1);
}

watch(liveryCount, (val) => {
  if (val !== liverySlots.value.length) syncLiverySlotsToCount(val);
});

// ---- Step 3 handlers ----
async function pickOutFolder() {
  picking.value = true;
  try {
    const res = await api("/api/pick", { kind: "out_dir", initial_dir: outDir.value || extModDir.value || "" });
    if (res.path) outDir.value = res.path;
  } catch (e) {
    alert(e.message);
  } finally {
    picking.value = false;
  }
}

function collectOverrides() {
  const mats = {};
  if (kn5Report.value?.classification?.materials) {
    for (const m of kn5Report.value.classification.materials) {
      const chosen = matOverrides[m.name];
      if (chosen && chosen !== m.ams2_shader) mats[m.name] = chosen;
    }
  }
  return Object.keys(mats).length ? { materials: mats } : {};
}

function collectHudOverrides() {
  const out = {};
  for (const [k, v] of Object.entries(hudOverrides)) {
    if (v) out[k] = v;
  }
  return Object.keys(out).length ? out : null;
}

function runVanillaClone() {
  if (!isVanillaSource.value || !selectedVanillaName.value || !vanillaCloneName.value.trim() || !vanillaCloneDisplay.value.trim() || job.running) return;
  vanillaCloneResult.value = null;
  modActionMsg.value = "";
  modError.value = "";
  runJob(
    "clone_vanilla",
    {
      mod_dir: selectedCar.value?.root_dir || installedData.value.game_dir || null,
      vanilla_car: selectedVanillaName.value,
      clone_name: vanillaCloneName.value.trim(),
      clone_display: vanillaCloneDisplay.value.trim(),
      clone_class: vanillaCloneClass.value.trim(),
    },
    async (doneJob) => {
      if (!doneJob.error && doneJob.result) {
        vanillaCloneResult.value = doneJob.result;
        await loadInstalledMods(true);
      }
    }
  );
}

function selectClonedVanillaMod() {
  const crd = vanillaCloneResult.value?.target_crd;
  sourceTab.value = "installed";
  if (crd) selectedInstalledCrd.value = crd;
}

function runSwap() {
  if (!canRun.value) return;
  swapResult.value = null;
  modActionMsg.value = "";
  runJob(
    "swap_mod_3d",
    {
      mod_dir: selectedCar.value.root_dir,
      car_crd_rel: selectedCar.value.crd_rel,
      target_mode: effectiveMode.value,
      clone_name: effectiveMode.value === "clone" ? cloneName.value.trim() : "",
      clone_display: effectiveMode.value === "clone" ? cloneDisplay.value.trim() : "",
      clone_class: effectiveMode.value === "clone" ? cloneClass.value.trim() : "",
      kn5: kn5Path.value.trim(),
      ac_dir: acDir.value.trim() || null,
      skin_dir: liveryMode.value === "custom" ? (liverySlots.value[0] || null) : (skinChoice.value || null),
      import_all_skins: liveryMode.value === "all" ? importAllSkins.value : false,
      skin_slots: liveryMode.value === "custom" ? liverySlots.value.map(p => p || "") : null,
      out_dir: effectiveMode.value === "export" ? (effectiveOutDir.value || null) : null,
      overrides: collectOverrides(),
      hud_overrides: collectHudOverrides(),
      compressed_dds: compressedDds.value,
      max_tex_dim: Number(maxTexDim.value) || 0,
      bake_detail: bakeDetail.value,
      keep_mod_tyres: keepModTyres.value,
      align_wheels: alignWheels.value,
      align_cockpit_cam: alignCockpitCam.value,
      generate_lods: generateLods.value,
    },
    async (doneJob) => {
      if (!doneJob.error && doneJob.result) {
        swapResult.value = doneJob.result;
        if (isInstalledSource.value) {
          await loadInstalledMods(true);
        }
      }
    }
  );
}

function fmtDim(v) {
  return v ? `${Number(v).toFixed(3)} m` : "—";
}

onMounted(() => {
  loadInstalledMods(false);
  loadVanillaCars(false);
});

async function loadVanillaCars(refresh = false) {
  vanillaLoading.value = true;
  try {
    const res = await api("/api/donors" + (refresh ? "?refresh=1" : ""));
    vanillaData.value = { cars: res.cars || [] };
    if (!selectedVanillaName.value && vanillaData.value.cars.length) {
      selectedVanillaName.value = vanillaData.value.cars[0].name;
    }
  } catch (e) {
    modError.value = String(e?.message || e);
  } finally {
    vanillaLoading.value = false;
  }
}

const filteredShaders = computed(() => {
  const q = shaderFilter.value.trim().toLowerCase();
  if (!q) return shaderList.value;
  return shaderList.value.filter((s) =>
    `${s.name} ${s.filename} ${s.shader_key} ${Object.values(s.textures || {}).join(" ")}`.toLowerCase().includes(q)
  );
});

async function openShaderEditor(car) {
  shaderEditorOpen.value = true;
  shaderError.value = "";
  shaderSaveMsg.value = "";
  shaderDirty.value = new Set();
  await nextTick();
  document.getElementById("shader-editor-card")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  if (!car) {
    if (!shaderEditorCar.value) {
      shaderList.value = [];
      shaderCarDirs.value = [];
    }
    return;
  }
  shaderEditorCar.value = { ...car };
  shaderLoading.value = true;
  try {
    const rootDir = encodeURIComponent(car.root_dir || installedData.value.game_dir || "");
    const carDir = encodeURIComponent(car.car_dir_rel || "");
    const res = await api(`/api/mod/shaders?root_dir=${rootDir}&car_dir_rel=${carDir}`);
    shaderList.value = (res.materials || res.shaders || []).map((s) => ({ ...s, params: { ...(s.params || {}) } }));
    shaderCarDirs.value = res.car_dirs || [];
    shaderEditorCar.value = {
      ...shaderEditorCar.value,
      root_dir: res.root_dir,
      car_dir: res.car_dir || "",
      car_dir_rel: res.car_dir_rel,
      display: car.display || (res.car_dir ? res.car_dir.replace(/\\/g, "/").split("/").pop() : res.car_dir_rel),
    };
  } catch (e) {
    shaderList.value = [];
    shaderCarDirs.value = [];
    shaderError.value = String(e?.message || e);
  } finally {
    shaderLoading.value = false;
  }
}

async function pickShaderModFolder() {
  picking.value = true;
  shaderError.value = "";
  shaderSaveMsg.value = "";
  try {
    const init = shaderEditorCar.value?.car_dir || shaderEditorCar.value?.root_dir || installedData.value.game_dir || "";
    const res = await api("/api/pick", { kind: "shader_mod_dir", initial_dir: init });
    if (res.path) {
      await openShaderEditor({ root_dir: res.path, car_dir_rel: "", display: res.path.replace(/\\/g, "/").split("/").pop() });
    }
  } catch (e) {
    shaderError.value = String(e?.message || e);
  } finally {
    picking.value = false;
  }
}

async function switchShaderCarDir(newCarDirRel) {
  if (!shaderEditorCar.value?.root_dir) return;
  await openShaderEditor({
    root_dir: shaderEditorCar.value.root_dir,
    car_dir_rel: newCarDirRel,
    display: newCarDirRel.split("/").pop(),
  });
}

function markShaderDirty(fileName) {
  const next = new Set(shaderDirty.value);
  next.add(fileName);
  shaderDirty.value = next;
}

async function saveShaderEdits() {
  if (!shaderEditorCar.value) return;
  shaderSaving.value = true;
  shaderError.value = "";
  shaderSaveMsg.value = "";
  try {
    const toSave = shaderList.value.filter((s) => shaderDirty.value.has(s.filename) || shaderDirty.value.size === 0);
    const updates = toSave.map((s) => ({
      filename: s.filename,
      shader_key: s.shader_key,
      cull: s.cull,
      params: s.params,
    }));
    const res = await api("/api/mod/shaders/save", {
      root_dir: shaderEditorCar.value.root_dir || installedData.value.game_dir || "",
      car_dir_rel: shaderEditorCar.value.car_dir_rel,
      updates,
    });
    shaderDirty.value = new Set();
    const count = Array.isArray(res.updated) ? res.updated.length : res.updated;
    shaderSaveMsg.value = `Shaders actualizados (${count} archivo(s) .mtx). Ya podés probar en AMS 2 sin rearmar el 3D.`;
  } catch (e) {
    shaderError.value = String(e?.message || e);
  } finally {
    shaderSaving.value = false;
  }
}
</script>

<template>
  <div class="row" style="justify-content:space-between; align-items:flex-start; gap:12px">
    <div>
      <h1>Reemplazar 3D de un Vehículo MOD</h1>
      <p class="lead">
        Importá un modelo <code>.kn5</code> de Assetto Corsa sobre un vehículo <b>MOD</b> de Automobilista 2.
        Mantiene la física, sonidos y UI del mod base — solo reemplaza el 3D, texturas y (opcionalmente) alinea ruedas y cámara del piloto.
      </p>
    </div>
    <button class="ghost" @click="shaderEditorOpen ? (shaderEditorOpen = false) : openShaderEditor(selectedCar?.car_dir_rel ? selectedCar : null)">
      {{ shaderEditorOpen ? "Ocultar Editor de Shaders" : "Modificar Shaders (.mtx)" }}
    </button>
  </div>

  <!-- ==================== PASO 1: VEHÍCULO MOD DESTINO ==================== -->
  <div class="card">
    <div class="step-head">
      <span class="step-num" :class="{ done: !!selectedCar }">1</span>
      <div>
        <b>Vehículo MOD de Automobilista 2 (Base)</b>
        <div class="help" style="margin:0">Elegí un mod ya instalado en AMS 2 (solo mods registrados en <code>UserData\Mods\</code>, nunca autos vanilla) o una carpeta externa.</div>
      </div>
    </div>

    <div class="tabs" style="margin-top:8px">
      <button :class="{ active: sourceTab === 'installed' }" @click="sourceTab = 'installed'">
        Mods instalados en AMS 2 ({{ installedData.cars?.length || 0 }})
      </button>
      <button :class="{ active: sourceTab === 'vanilla' }" @click="sourceTab = 'vanilla'">
        Autos Vanilla de AMS 2 ({{ vanillaData.cars?.length || 0 }})
      </button>
      <button :class="{ active: sourceTab === 'external' }" @click="sourceTab = 'external'">
        Carpeta de Mod externa (para AMS2CM / JSGME)
      </button>
    </div>

    <!-- TAB A: Installed AMS 2 Mods -->
    <template v-if="sourceTab === 'installed'">
      <div class="row" style="justify-content:space-between; margin-bottom:6px">
        <span style="font-size:0.86em; color:var(--muted)">
          AMS 2: <code>{{ installedData.game_dir || "No detectado" }}</code>
        </span>
        <button class="ghost small" @click="loadInstalledMods(true)" :disabled="installedLoading || job.running">
          {{ installedLoading ? "Buscando..." : "Actualizar lista" }}
        </button>
      </div>

      <div v-if="!installedData.cars?.length && !installedLoading" class="help">
        No se detectaron vehículos mod sueltos en <code>UserData\Mods\</code>. Instalá un mod con AMS2CM o usá la pestaña <b>Carpeta de Mod externa</b>.
      </div>

      <div v-else class="mod-list">
        <div
          v-for="c in installedData.cars"
          :key="c.crd_rel"
          class="mod-item"
          :class="{ sel: selectedInstalledCrd === c.crd_rel }"
          @click="selectedInstalledCrd = c.crd_rel"
        >
          <div>
            <b>{{ c.display }}</b>
            <span style="opacity:0.65; margin-left:8px; font-size:0.86em"><code>{{ c.name }}</code> · {{ c.cls || "Sin clase" }}</span>
            <div style="font-size:0.82em; color:var(--muted); margin-top:2px">
              Mod: <code>{{ c.user_mod_name }}</code> · <code>{{ c.car_dir_rel }}</code>
            </div>
          </div>
          <div class="row" style="gap:6px" @click.stop>
            <span v-if="c.has_backup" class="badge warn">3D reemplazado</span>
            <span v-if="c.is_kn5_clone" class="badge ok">{{ c.clone_kind === 'vanilla' ? 'Clon Vanilla' : 'Clon KN5' }}</span>
            <button v-if="c.car_dir_rel && c.mtx_count > 0" class="ghost small" @click="openShaderEditor(c)" :disabled="job.running">
              Editar Shaders
            </button>
            <button v-if="c.has_backup" class="ghost small" @click="restoreInstalledCar(c)" :disabled="job.running">
              Restaurar 3D original
            </button>
            <button v-if="c.is_kn5_clone" class="ghost small" @click="exportCloneZip(c.user_mod_name)" :disabled="picking || zipExporting || job.running">
              {{ zipExporting ? "Comprimiendo..." : "Exportar .zip (AMS2CM)" }}
            </button>
            <button v-if="c.is_kn5_clone" class="ghost small" @click="uninstallClonedCar(c)" :disabled="job.running">
              Desinstalar clon
            </button>
          </div>
        </div>
      </div>
    </template>

    <!-- TAB B: Vanilla AMS 2 Cars (always cloned, never modifies original game files) -->
    <template v-else-if="sourceTab === 'vanilla'">
      <div class="row" style="justify-content:space-between; margin-bottom:8px; gap:10px">
        <input
          v-model="vanillaFilter"
          placeholder="Buscar auto vanilla (ej: Porsche, GT3, Formula...)"
          style="max-width:360px"
        />
        <button class="ghost small" @click="loadVanillaCars(true)" :disabled="vanillaLoading || job.running">
          {{ vanillaLoading ? "Leyendo .bff..." : "Refrescar lista vanilla" }}
        </button>
      </div>
      <div class="help" style="margin-bottom:8px">
        Podés clonar cualquier auto vanilla <b>tal cual está</b> (sin cambiar 3D ni físicas) para editarlo libremente como mod independiente, o usarlo como base para importar un <code>.kn5</code> en el Paso 2. Nunca se modifican los archivos originales del juego.
      </div>
      <div class="mod-list">
        <div
          v-for="c in filteredVanillaCars"
          :key="c.name"
          class="mod-item"
          :class="{ sel: selectedVanillaName === c.name }"
          @click="selectedVanillaName = c.name"
        >
          <div>
            <b>{{ c.display || c.name }}</b>
            <span style="opacity:0.65; margin-left:8px; font-size:0.86em"><code>{{ c.name }}</code> · {{ c.cls || "Sin clase" }}</span>
          </div>
          <span class="badge">Vanilla</span>
        </div>
      </div>

      <!-- Direct standalone vanilla clone (zero model/physics replacement) -->
      <div v-if="selectedCar && isVanillaSource" style="margin-top:12px; padding:12px; background:rgba(255,255,255,0.03); border-radius:6px; border:1px solid var(--line)">
        <div style="margin-bottom:8px">
          <b>Clonar "{{ selectedCar.display }}" directamente como Mod independiente (sin reemplazar 3D ni físicas)</b>
          <div class="help" style="margin:2px 0 0">
            Extrae su 3D (<code>.vhf</code>/<code>.meb</code>), materiales, texturas, físicas (<code>.vdfm</code>/<code>.cdfbin</code>/<code>.sdfbin</code>/<code>.edfbin</code>/<code>.gdfbin</code>), cockpit, cámaras, sonido y miniaturas a <code>UserData\Mods\</code> y <code>Vehicles\</code>, listo para editar libremente.
          </div>
        </div>
        <div class="grid">
          <label class="f">
            Nombre visible en el menú de AMS 2
            <input v-model="vanillaCloneDisplay" placeholder="Ej: ARC Camaro (Mod)" :disabled="job.running" />
          </label>
          <label class="f">
            Nombre interno (carpeta / ID, sin espacios)
            <input v-model="vanillaCloneName" placeholder="Ej: arc_camaro_mod" :disabled="job.running" />
          </label>
          <label class="f">
            Clase en el menú (opcional)
            <input v-model="vanillaCloneClass" :placeholder="selectedCar.cls || 'Misma clase vanilla'" :disabled="job.running" />
          </label>
        </div>
        <div class="row" style="gap:10px; margin-top:10px">
          <button @click="runVanillaClone" :disabled="job.running || !vanillaCloneName.trim() || !vanillaCloneDisplay.trim()">
            {{ job.running ? "Clonando vehículo vanilla..." : "Clonar vehículo Vanilla como Mod independiente" }}
          </button>
          <button v-if="vanillaCloneResult?.out_dir" class="ghost" @click="api('/api/open', { path: vanillaCloneResult.out_dir })">
            Abrir carpeta generada
          </button>
        </div>

        <div v-if="vanillaCloneResult" class="alert-ok" style="margin-top:10px">
          <b>¡Vehículo vanilla clonado como "{{ vanillaCloneResult.target_car }}"!</b>
          <br />
          <span style="font-size:0.9em; opacity:0.92">
            Extraídos: <b>{{ vanillaCloneResult.meb_count }}</b> <code>.meb</code> ·
            <b>{{ vanillaCloneResult.bmt_count }}</b> <code>.bmt</code> ·
            <b>{{ vanillaCloneResult.dds_count }}</b> <code>.dds</code> ·
            <b>{{ vanillaCloneResult.physics_files }}</b> físicas ·
            <b>{{ vanillaCloneResult.preview_count }}</b> miniaturas
          </span>
          <div style="margin-top:6px; font-size:0.86em">
            Registrado en <code>{{ vanillaCloneResult.user_mod_dir }}</code> (y archivos sueltos en <code>{{ vanillaCloneResult.out_dir }}</code>). Ya podés editarlo o elegirlo en AMS 2 sin tocar el auto vanilla.
          </div>
          <div class="row" style="gap:8px; margin-top:8px">
            <button class="ghost small" @click="selectClonedVanillaMod">
              Ver en "Mods instalados"
            </button>
            <button v-if="vanillaCloneResult.clone_name" @click="exportCloneZip(vanillaCloneResult.clone_name)" :disabled="picking || zipExporting">
              {{ zipExporting ? "Exportando .zip..." : "Exportar .zip para Content Manager (AMS2CM)" }}
            </button>
          </div>
        </div>
      </div>
    </template>

    <!-- TAB C: External Mod Folder -->
    <template v-else>
      <div class="row" style="gap:10px">
        <button @click="pickExtModFolder" :disabled="picking || modLoading || job.running">
          {{ picking ? "Abriendo diálogo..." : (modLoading ? "Analizando mod..." : (extModInfo ? "Cambiar carpeta del Mod..." : "Seleccionar carpeta del Mod...")) }}
        </button>
        <span v-if="extModInfo" style="font-size:0.92em">
          <b>{{ extModInfo.mod_name }}</b>
          <span style="opacity:0.65; margin-left:6px; word-break:break-all">{{ extModInfo.mod_dir }}</span>
        </span>
        <span v-else class="status">Ninguna carpeta seleccionada.</span>
        <button v-if="extModDir" class="ghost small" @click="clearExtMod" :disabled="job.running">Limpiar</button>
      </div>

      <div v-if="extModInfo && extModInfo.cars.length > 1" style="margin-top:10px; max-width:460px">
        <label class="f">
          Vehículo dentro del pack ({{ extModInfo.cars.length }} detectados)
          <select v-model="selectedExtCrd">
            <option v-for="c in extModInfo.cars" :key="c.crd_rel" :value="c.crd_rel">
              {{ c.display }} ({{ c.name }}) — {{ c.cls || "Sin clase" }}
            </option>
          </select>
        </label>
      </div>
    </template>

    <div v-if="modActionMsg" class="alert-ok" style="margin-top:10px">{{ modActionMsg }}</div>
    <div v-if="modError" class="alert-err" style="margin-top:10px">{{ modError }}</div>

    <div v-if="selectedCar" style="margin-top:12px; padding-top:10px; border-top:1px solid var(--line)">
      <div class="row" style="gap:12px; font-size:0.88em">
        <span>VHF: <code>{{ selectedCar.render_model }}</code></span>
        <span>Mallas: <b>{{ selectedCar.meb_count }}</b> <code>.meb</code></span>
        <span class="badge" :class="selectedCar.can_align_wheels ? 'ok' : 'warn'">
          {{ selectedCar.can_align_wheels ? "Física de ruedas editable (.sdfbin/.vdfm)" : "Sin .sdfbin/.vdfm sueltos" }}
        </span>
        <span class="badge" :class="selectedCar.has_mod_tyres ? 'ok' : ''">
          {{ selectedCar.has_mod_tyres ? "Neumáticos del mod detectados" : "Usará neumáticos del .kn5" }}
        </span>
      </div>
    </div>
  </div>

  <!-- ==================== PASO 2: MODELO .KN5 ==================== -->
  <div
    class="card"
    :style="dragging ? 'border-color:#e53935; background:rgba(229,57,53,0.08)' : ''"
    @dragover.prevent="dragging = true"
    @dragleave.prevent="onDragLeave"
    @drop.prevent="onDropKn5"
  >
    <div class="step-head">
      <span class="step-num" :class="{ done: !!(kn5Report && !kn5Report.encrypted) }">2</span>
      <div>
        <b>Modelo 3D de Assetto Corsa (<code>.kn5</code>)</b>
        <div class="help" style="margin:0">Elegí el archivo <code>.kn5</code> desencriptado o arrastralo aquí. Se detectan automáticamente <code>skins/</code> y <code>data/*.ini</code>.</div>
      </div>
    </div>

    <div style="display:grid; gap:10px; margin-top:10px">
      <div class="row" style="gap:10px">
        <button @click="pickKn5File" :disabled="picking || uploading || kn5Loading || job.running">
          {{ picking ? "Abriendo diálogo..." : (uploading ? "Cargando archivo..." : (kn5Loading ? "Inspeccionando..." : (kn5Path ? "Cambiar archivo .kn5..." : "Seleccionar archivo .kn5..."))) }}
        </button>
        <span v-if="kn5Path" style="font-size:0.93em">
          <b>{{ kn5FileName }}</b>
          <span style="opacity:0.65; margin-left:6px; word-break:break-all">{{ kn5Path }}</span>
        </span>
        <span v-else class="status">Ningún archivo seleccionado — hacé clic o arrastrá un <code>.kn5</code> acá.</span>
        <button v-if="kn5Path" class="ghost small" @click="clearKn5" :disabled="job.running">Limpiar</button>
      </div>

      <div v-if="kn5Path" class="row" style="gap:14px; align-items:flex-end">
        <div style="flex:1; min-width:260px">
          <div class="help" style="margin-bottom:4px">Carpeta del auto en AC (opcional — para <code>skins/</code> y <code>data/*.ini</code>)</div>
          <div class="row" style="gap:8px">
            <button class="ghost small" @click="pickAcFolder" :disabled="picking || kn5Loading || job.running">
              {{ acDir ? "Cambiar carpeta AC..." : "Seleccionar carpeta AC..." }}
            </button>
            <span v-if="acDir" style="font-size:0.86em; opacity:0.8; word-break:break-all">{{ acDir }}</span>
            <span v-else class="status" style="opacity:0.75">Auto-detectada junto al <code>.kn5</code></span>
            <button v-if="acDir" class="ghost small" @click="clearAcFolder" :disabled="job.running">Limpiar</button>
          </div>
        </div>

        <div v-if="kn5Report && !kn5Report.encrypted" class="livery-box">
          <div class="row" style="justify-content:space-between; margin-bottom:8px">
            <div>
              <b>Liveries / Skins de Assetto Corsa</b>
              <span style="margin-left:8px; font-size:0.86em; color:var(--muted)">
                ({{ kn5Report.skins?.length || 0 }} encontradas en <code>skins/</code>)
              </span>
            </div>
            <div class="row" style="gap:6px">
              <button
                class="small"
                :class="liveryMode === 'all' ? '' : 'ghost'"
                @click="liveryMode = 'all'"
                :disabled="job.running"
              >
                Importar todas ({{ kn5Report.skins?.length || 1 }})
              </button>
              <button
                class="small"
                :class="liveryMode === 'custom' ? '' : 'ghost'"
                @click="liveryMode = 'custom'"
                :disabled="job.running"
              >
                Elegir cantidad y asignar slots ({{ liveryCount }})
              </button>
            </div>
          </div>

          <template v-if="liveryMode === 'all'">
            <div class="row" style="gap:10px; align-items:center">
              <img v-if="skinPreviewUrl(skinChoice)" :src="skinPreviewUrl(skinChoice)" class="livery-thumb" alt="preview" />
              <div v-else class="livery-thumb-empty">KN5</div>
              <label class="f" style="flex:1; min-width:240px">
                Skin principal (Slot #1 · Livery 51)
                <select v-model="skinChoice" :disabled="job.running">
                  <option value="">(Usar solo texturas internas del .kn5)</option>
                  <option v-for="s in (kn5Report.skins || [])" :key="s.path" :value="s.path">
                    {{ s.label }}{{ s.overrides?.length ? ` (${s.overrides.join(", ")})` : " (sin texturas 3D)" }}
                  </option>
                </select>
              </label>
            </div>
            <label v-if="kn5Report.skins?.length" class="row" style="gap:6px; margin-top:8px; font-size:0.88em">
              <input type="checkbox" v-model="importAllSkins" :disabled="job.running" />
              Importar TODAS las skins/liveries disponibles ({{ kn5Report.skins.length }}) en los slots #51–#{{ 50 + kn5Report.skins.length }}
            </label>
          </template>

          <template v-else>
            <div class="row" style="gap:10px; margin-bottom:10px; align-items:center">
              <label class="row" style="gap:6px; font-size:0.9em">
                <b>Cantidad de liveries:</b>
                <button class="ghost small" @click="syncLiverySlotsToCount(liveryCount - 1)" :disabled="job.running || liveryCount <= 1">−</button>
                <input
                  type="number"
                  min="1"
                  max="64"
                  v-model.number="liveryCount"
                  style="width:74px; text-align:center; padding:4px 8px"
                  :disabled="job.running"
                />
                <button class="ghost small" @click="addSlot" :disabled="job.running || liveryCount >= 64">+</button>
              </label>
              <button class="ghost small" @click="fillSlotsSequentially()" :disabled="job.running || !(kn5Report.skins?.length)">
                Rellenar en orden
              </button>
              <button v-if="kn5Report.skins?.length" class="ghost small" @click="fillSlotsSequentially(kn5Report.skins.length)" :disabled="job.running">
                Usar todas ({{ kn5Report.skins.length }})
              </button>
            </div>

            <div class="livery-slots">
              <div v-for="(slotPath, idx) in liverySlots" :key="idx" class="livery-slot-row">
                <span class="badge" :class="{ ok: idx === 0 }" style="min-width:84px; text-align:center">
                  Slot #{{ idx + 1 }}{{ idx === 0 ? " ★" : "" }}
                </span>
                <img v-if="skinPreviewUrl(slotPath)" :src="skinPreviewUrl(slotPath)" class="livery-thumb" alt="preview" />
                <div v-else class="livery-thumb-empty">KN5</div>
                <select v-model="liverySlots[idx]" :disabled="job.running" style="flex:1; min-width:200px">
                  <option value="">(Texturas internas del .kn5)</option>
                  <option v-for="s in (kn5Report.skins || [])" :key="s.path" :value="s.path">
                    {{ s.label }}{{ s.overrides?.length ? ` (${s.overrides.join(", ")})` : " (sin texturas 3D)" }}
                  </option>
                </select>
                <div class="row" style="gap:4px">
                  <button class="ghost small" title="Subir slot" @click="moveSlot(idx, -1)" :disabled="job.running || idx === 0">↑</button>
                  <button class="ghost small" title="Bajar slot" @click="moveSlot(idx, 1)" :disabled="job.running || idx === liverySlots.length - 1">↓</button>
                  <button class="ghost small" title="Quitar slot" @click="removeSlot(idx)" :disabled="job.running || liverySlots.length <= 1">×</button>
                </div>
              </div>
            </div>
            <div class="help" style="margin:6px 0 0">
              Elegí qué skin de AC va en cada slot de Automobilista 2 (Livery 51–{{ 50 + liverySlots.length }}). El <b>Slot #1 ★</b> define las texturas base del modelo.
            </div>
          </template>
        </div>
      </div>

      <div v-if="kn5Error" class="alert-err">{{ kn5Error }}</div>

      <div v-if="kn5Report" style="margin-top:4px; padding-top:12px; border-top:1px solid var(--line)">
        <div v-if="kn5Report.encrypted" class="alert-err">
          <b>Archivo .kn5 encriptado (protección CSP) — no se puede importar</b>
          <ul style="margin:6px 0 0 18px">
            <li v-for="r in kn5Report.encryption.reasons" :key="r">{{ r }}</li>
          </ul>
        </div>

        <template v-else>
          <div class="row" style="gap:10px; font-size:0.92em">
            <b>{{ kn5Report.name }}.kn5</b>
            <span class="badge">v{{ kn5Report.version }} · {{ kn5Report.size_mb }} MB</span>
            <span>{{ kn5Report.total_tris.toLocaleString() }} tris · {{ kn5Report.meshes }} mallas · {{ kn5Report.materials }} materiales · {{ kn5Report.textures }} texturas</span>
            <span class="badge ok">{{ kn5Report.classification.drive_side }}</span>
            <span v-if="kn5Report.ac_lods?.length" class="badge ok">
              LODs AC: {{ kn5Report.ac_lods.map(l => `${l.tag.toUpperCase()} (${l.name})`).join(" · ") }}
            </span>
            <span v-if="kn5Report.ac_data_found?.length" style="opacity:0.8">AC data/: <code>{{ kn5Report.ac_data_found.join(", ") }}</code></span>
          </div>

          <table class="cmp-table" v-if="kn5Report.classification.dimensions">
            <thead>
              <tr>
                <th>Geometría de ruedas</th>
                <th>Mod base{{ selectedCar ? ` (${selectedCar.name})` : "" }}</th>
                <th>Modelo .kn5</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <td>Distancia entre ejes (Wheelbase)</td>
                <td>{{ fmtDim(selectedCar?.visual_dims?.wheelbase_m || selectedCar?.physics_dims?.wheelbase_m) }}</td>
                <td><b>{{ fmtDim(kn5Report.classification.dimensions.wheelbase_m) }}</b></td>
              </tr>
              <tr>
                <td>Trocha delantera / trasera</td>
                <td>
                  {{ fmtDim(selectedCar?.visual_dims?.track_front_m || selectedCar?.physics_dims?.track_front_m) }} /
                  {{ fmtDim(selectedCar?.visual_dims?.track_rear_m || selectedCar?.physics_dims?.track_rear_m) }}
                </td>
                <td>
                  <b>{{ fmtDim(kn5Report.classification.dimensions.track_front_m) }} / {{ fmtDim(kn5Report.classification.dimensions.track_rear_m) }}</b>
                </td>
              </tr>
              <tr>
                <td>Neumáticos F / R</td>
                <td>
                  <template v-if="selectedCar?.vdfm_wheels">
                    Ø {{ selectedCar.vdfm_wheels.FL.diameter.toFixed(3) }} m / {{ selectedCar.vdfm_wheels.RL.diameter.toFixed(3) }} m
                  </template>
                  <template v-else>—</template>
                </td>
                <td>
                  <b>{{ kn5Report.classification.dimensions.tyre_size_front || "—" }} / {{ kn5Report.classification.dimensions.tyre_size_rear || kn5Report.classification.dimensions.tyre_size_front || "—" }}</b>
                </td>
              </tr>
            </tbody>
          </table>

          <div v-if="kn5Report.classification.warnings?.length" style="margin-top:8px; color:var(--warn); font-size:0.88em">
            <div v-for="w in kn5Report.classification.warnings" :key="w">⚠ {{ w }}</div>
          </div>

          <details style="margin-top:10px">
            <summary style="cursor:pointer"><b>Partes y luces detectadas ({{ Object.keys(kn5Report.classification.roles).length }} roles)</b></summary>
            <div style="display:grid; grid-template-columns:repeat(auto-fill, minmax(210px, 1fr)); gap:6px; margin-top:8px; font-size:0.85em">
              <div v-for="(info, role) in kn5Report.classification.roles" :key="role" style="padding:6px 8px; background:rgba(255,255,255,0.04); border-radius:4px">
                <b>{{ role }}</b>: {{ info.meshes }} mallas ({{ info.tris.toLocaleString() }} tris)
              </div>
            </div>
            <div v-if="Object.keys(kn5Report.classification.lights).length" style="margin-top:8px; font-size:0.85em">
              <b>Luces:</b>
              <span v-for="(nodes, lk) in kn5Report.classification.lights" :key="lk" style="margin-right:10px">
                <code>{{ lk }}</code> ({{ nodes.length }})
              </span>
            </div>
          </details>

          <details style="margin-top:10px">
            <summary style="cursor:pointer"><b>Mapeo de shaders por material ({{ kn5Report.classification.materials.length }} materiales — clic para ajustar)</b></summary>
            <table class="cmp-table" style="margin-top:8px">
              <thead>
                <tr>
                  <th>Material AC</th>
                  <th>Shader AC</th>
                  <th>Roles</th>
                  <th>Tris</th>
                  <th>Shader AMS 2</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="m in kn5Report.classification.materials" :key="m.id">
                  <td><code>{{ m.name }}</code></td>
                  <td style="opacity:0.8">{{ m.ac_shader }}</td>
                  <td>{{ m.roles.join(", ") }}</td>
                  <td>{{ m.tris.toLocaleString() }}</td>
                  <td>
                    <select v-model="matOverrides[m.name]" style="padding:4px 8px">
                      <option v-for="s in SHADERS" :key="s" :value="s">{{ s }}</option>
                    </select>
                  </td>
                </tr>
              </tbody>
            </table>
          </details>

          <details v-if="kn5Report.classification.hud_candidates?.length" style="margin-top:10px">
            <summary style="cursor:pointer"><b>Pantallas y espejos de cabina ({{ kn5Report.classification.hud_candidates.length }} detectados — clic para reasignar)</b></summary>
            <table class="cmp-table" style="margin-top:8px">
              <thead>
                <tr>
                  <th>Nodo</th>
                  <th>Material</th>
                  <th>Detectado</th>
                  <th>Tris</th>
                  <th>Asignación</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="c in kn5Report.classification.hud_candidates" :key="c.node_idx">
                  <td><code>{{ c.node_name }}</code></td>
                  <td style="opacity:0.8">{{ c.mat_name }}</td>
                  <td><span class="badge">{{ c.detected }}</span></td>
                  <td>{{ c.tris }}</td>
                  <td>
                    <select v-model="hudOverrides[c.node_name]" style="padding:4px 8px">
                      <option v-for="r in HUD_ROLES" :key="r.value" :value="r.value">{{ r.label }}</option>
                    </select>
                  </td>
                </tr>
              </tbody>
            </table>
          </details>
        </template>
      </div>
    </div>
  </div>

  <!-- ==================== PASO 3: MODO Y APLICAR ==================== -->
  <div class="card">
    <div class="step-head">
      <span class="step-num" :class="{ done: !!swapResult }">3</span>
      <div>
        <b>Cómo aplicar el 3D</b>
        <div class="help" style="margin:0">
          {{ isVanillaSource
            ? "Los autos vanilla de AMS 2 siempre se clonan como un vehículo mod independiente (nunca se tocan los archivos originales del juego)."
            : (isInstalledSource ? "Elegí si querés reemplazar el 3D sobre este mismo mod o crear un vehículo independiente en el menú de AMS 2." : "Se clonará la carpeta del mod externo en una carpeta nueva lista para instalar con AMS2CM / JSGME.") }}
        </div>
      </div>
    </div>

    <div style="display:grid; gap:14px; margin-top:10px">
      <!-- Choice between Replace vs Clone (only for installed AMS 2 mods) -->
      <div v-if="isInstalledSource" class="mode-grid">
        <div class="mode-opt" :class="{ sel: targetMode === 'replace' }" @click="targetMode = 'replace'">
          <b>Reemplazar 3D en el mod instalado</b>
          <small>
            Aplica tu <code>.kn5</code> directamente sobre <b>{{ selectedCar?.display }}</b>.
            Guarda backup automático en <code>_kn5_backup\</code> para restaurar en 1 clic cuando quieras.
            Al abrir AMS 2, elegís el mismo mod y ya aparece con el nuevo 3D.
          </small>
        </div>
        <div class="mode-opt" :class="{ sel: targetMode === 'clone' }" @click="targetMode = 'clone'">
          <b>Clonar como vehículo nuevo independiente</b>
          <small>
            Crea un vehículo nuevo aparte (con su propio <code>.crd</code>, <code>UserData\Mods\</code>, <code>driveline.rg</code> y <code>.bff</code>)
            usando la misma física del mod. En el menú de AMS 2 aparecen <b>ambos</b> (el mod original y el clon).
          </small>
        </div>
      </div>

      <!-- Clone naming fields (when mode === 'clone') -->
      <div v-if="effectiveMode === 'clone'" class="grid" style="padding:12px; background:rgba(255,255,255,0.03); border-radius:6px; border:1px solid var(--line)">
        <label class="f">
          Nombre visible en el menú de AMS 2
          <input v-model="cloneDisplay" placeholder="Ej: Porsche 911 (992.2) GT3 Cup" :disabled="job.running" />
        </label>
        <label class="f">
          Nombre interno (carpeta / ID, sin espacios)
          <input v-model="cloneName" placeholder="Ej: porsche_992_2_cup" :disabled="job.running" />
        </label>
        <label class="f">
          Clase en el menú (opcional)
          <input v-model="cloneClass" :placeholder="selectedCar?.cls || 'Misma clase del mod base'" :disabled="job.running" />
        </label>
      </div>

      <!-- Output directory (only for external mod export) -->
      <div v-if="effectiveMode === 'export'" class="row" style="gap:10px">
        <button class="ghost small" @click="pickOutFolder" :disabled="picking || job.running">
          {{ outDir ? "Cambiar carpeta de salida..." : "Elegir carpeta de salida..." }}
        </button>
        <span style="font-size:0.88em; word-break:break-all">
          <span style="color:var(--muted)">Salida: </span>
          <code v-if="effectiveOutDir">{{ effectiveOutDir }}</code>
          <span v-else class="muted">(se definirá al elegir mod y .kn5)</span>
        </span>
        <button v-if="outDir" class="ghost small" @click="outDir = ''" :disabled="job.running">Auto</button>
      </div>

      <!-- 3D-only options -->
      <div class="row" style="gap:16px; padding-top:6px; border-top:1px solid var(--line)">
        <label class="row" style="gap:6px">
          <input type="checkbox" v-model="alignWheels" :disabled="!selectedCar?.can_align_wheels || job.running" />
          Alinear ruedas en física (<code>.sdfbin</code> / <code>.vdfm</code>)
        </label>
        <label class="row" style="gap:6px">
          <input type="checkbox" v-model="alignCockpitCam" :disabled="!selectedCar?.cockpit_bin_rel || job.running" />
          Ajustar cámara de cockpit al <code>.kn5</code>
        </label>
        <label class="row" style="gap:6px">
          <input type="checkbox" v-model="keepModTyres" :disabled="!selectedCar?.has_mod_tyres || job.running" />
          Conservar neumáticos del mod (deformables)
        </label>
      </div>

      <div class="row" style="gap:16px">
        <label class="row" style="gap:6px">
          <input type="checkbox" v-model="bakeDetail" :disabled="job.running" />
          Hornear detalles AC (<code>txDetail</code>: carbono, cuero, llantas)
        </label>
        <label class="row" style="gap:6px">
          <input type="checkbox" v-model="compressedDds" :disabled="job.running" />
          Comprimir DDS (DXT1/DXT5)
        </label>
        <span v-if="kn5Report?.ac_lods?.length" class="badge ok" title="Se usarán los archivos .kn5 de LOD reales encontrados en la carpeta de AC">
          LODs reales de AC ({{ kn5Report.ac_lods.map(l => l.tag.toUpperCase()).join("/") }})
        </span>
        <label v-else class="row" style="gap:6px" title="Si la carpeta de AC no trae archivos LODB/LODC/LODD, genera un LODB automático">
          <input type="checkbox" v-model="generateLods" :disabled="job.running" />
          Generar LOD B automático (no hay LOD .kn5)
        </label>
        <label class="row" style="gap:6px">
          Textura máx:
          <select v-model.number="maxTexDim" style="width:auto; padding:4px 8px" :disabled="job.running">
            <option :value="1024">1024 px</option>
            <option :value="2048">2048 px</option>
            <option :value="4096">4096 px</option>
            <option :value="0">Original</option>
          </select>
        </label>
      </div>

      <div class="row" style="gap:10px; margin-top:4px">
        <button @click="runSwap" :disabled="!canRun">
          <template v-if="job.running">Procesando 3D...</template>
          <template v-else-if="effectiveMode === 'replace'">Reemplazar 3D en el mod instalado</template>
          <template v-else-if="effectiveMode === 'clone'">Clonar como vehículo nuevo en AMS 2</template>
          <template v-else>Exportar Mod con nuevo 3D</template>
        </button>
        <button v-if="swapResult?.out_dir" class="ghost" @click="api('/api/open', { path: swapResult.out_dir })">
          Abrir carpeta generada
        </button>
      </div>

      <div v-if="swapResult" class="alert-ok">
        <b v-if="swapResult.mode === 'replace'">¡3D reemplazado en "{{ swapResult.target_car }}"!</b>
        <b v-else-if="swapResult.mode === 'clone'">¡Vehículo nuevo "{{ swapResult.target_car }}" instalado en AMS 2!</b>
        <b v-else>¡Paquete Mod exportado! — {{ swapResult.target_car }}</b>
        <br />
        <span style="font-size:0.9em; opacity:0.92">
          Generados: <b>{{ swapResult.meb_count }}</b> <code>.meb</code> · <b>{{ swapResult.mtx_count }}</b> <code>.mtx</code> · <b>{{ swapResult.dds_count }}</b> <code>.dds</code>
          · Liveries: <b>{{ swapResult.liveries_count || 1 }}</b>
          <template v-if="swapResult.ac_lods_used?.length"> · LODs AC: <b>{{ swapResult.ac_lods_used.map(x => x.toUpperCase()).join("/") }}</b></template>
          · Neumáticos: <b>{{ swapResult.using_mod_tyres ? "del mod (redimensionados)" : "del .kn5" }}</b>
          · Ruedas alineadas: <b>{{ swapResult.wheel_alignment?.aligned ? "Sí" : "No" }}</b>
          · Cámara cockpit: <b>{{ swapResult.cockpit_eye_updated ? "Actualizada" : "Sin cambios" }}</b>
        </span>
        <div v-if="swapResult.mode === 'replace'" style="margin-top:6px; font-size:0.86em">
          Abrí Automobilista 2 y seleccioná <b>{{ swapResult.target_car }}</b>. Podés revertir en cualquier momento con el botón <b>Restaurar 3D original</b> del Paso 1.
        </div>
        <div v-else-if="swapResult.mode === 'clone'" style="margin-top:6px; font-size:0.86em">
          Registrado en <code>{{ swapResult.user_mod_dir }}</code>. Abrí Automobilista 2 y vas a ver <b>{{ swapResult.target_car }}</b> en el menú junto al original.
        </div>
        <div v-else style="margin-top:6px; font-size:0.86em; word-break:break-all">
          Carpeta lista para AMS2CM / JSGME: <code>{{ swapResult.out_dir }}</code>
        </div>
        <div v-if="swapResult.mode === 'replace' || swapResult.mode === 'clone'" class="row" style="gap:8px; margin-top:8px">
          <button class="ghost small" @click="openShaderEditor({ root_dir: installedData.game_dir, car_dir_rel: swapResult.target_crd ? swapResult.target_crd.split('/').slice(0, -1).join('/') : selectedCar?.car_dir_rel, display: swapResult.target_car })">
            Ajustar Shaders (.mtx) sin rearmar
          </button>
          <button v-if="swapResult.mode === 'clone' && swapResult.clone_name" @click="exportCloneZip(swapResult.clone_name)" :disabled="picking || zipExporting">
            {{ zipExporting ? "Exportando .zip..." : "Exportar .zip para Content Manager (AMS2CM)" }}
          </button>
        </div>
        <div v-if="zipResult" style="margin-top:8px; font-size:0.86em; word-break:break-all">
          ✔ ZIP AMS2CM listo: <code>{{ zipResult.zip_path }}</code> ({{ zipResult.file_count }} archivos · {{ zipResult.size_mb }} MB)
          <button class="ghost small" style="margin-left:8px" @click="api('/api/open', { path: zipResult.zip_path })">Abrir carpeta</button>
        </div>
      </div>
    </div>
  </div>

  <!-- ==================== EDITOR DE SHADERS (.MTX) EN VIVO ==================== -->
  <div v-if="shaderEditorOpen" id="shader-editor-card" class="card" style="border-color:#4fc3f7">
    <div class="row" style="justify-content:space-between; align-items:center; margin-bottom:10px; gap:10px">
      <div>
        <b>Editor de Shaders (.mtx) en vivo{{ shaderEditorCar ? ` — ${shaderEditorCar.display || shaderEditorCar.name}` : "" }}</b>
        <div class="help" style="margin:0">
          Elegí la carpeta del mod o vehículo (con archivos <code>.mtx</code>) para editar shaders, <code>cull</code> y parámetros sin rearmar el 3D.
        </div>
      </div>
      <div class="row" style="gap:8px">
        <button @click="saveShaderEdits" :disabled="shaderSaving || shaderLoading || !shaderList.length">
          {{ shaderSaving ? "Guardando..." : "Guardar cambios de Shaders" }}
        </button>
        <button class="ghost small" @click="shaderEditorOpen = false">Cerrar</button>
      </div>
    </div>

    <div class="row" style="margin-bottom:10px; gap:10px; align-items:center; padding:8px 10px; background:rgba(255,255,255,0.03); border-radius:6px; border:1px solid var(--line)">
      <button @click="pickShaderModFolder" :disabled="picking || shaderLoading || shaderSaving">
        {{ picking ? "Abriendo ventana..." : (shaderEditorCar ? "Elegir otra carpeta del mod..." : "Elegir carpeta del mod...") }}
      </button>
      <span v-if="shaderEditorCar?.car_dir || shaderEditorCar?.root_dir" style="font-size:0.86em; word-break:break-all; flex:1">
        <code>{{ shaderEditorCar.car_dir || `${shaderEditorCar.root_dir}/${shaderEditorCar.car_dir_rel}` }}</code>
      </span>
      <span v-else class="status" style="flex:1">Ninguna carpeta seleccionada todavía.</span>
      <select
        v-if="shaderCarDirs.length > 1"
        :value="shaderEditorCar?.car_dir_rel"
        @change="switchShaderCarDir($event.target.value)"
        style="max-width:260px; padding:4px 8px"
      >
        <option v-for="cd in shaderCarDirs" :key="cd.car_dir_rel" :value="cd.car_dir_rel">{{ cd.label }}</option>
      </select>
      <button v-if="shaderEditorCar?.car_dir" class="ghost small" @click="api('/api/open', { path: shaderEditorCar.car_dir })">Abrir carpeta</button>
    </div>

    <div v-if="shaderList.length" class="row" style="margin-bottom:10px; gap:10px">
      <input v-model="shaderFilter" placeholder="Filtrar material o textura (ej: body, carbon, glass, exhaust...)" style="max-width:380px" />
      <span style="font-size:0.86em; color:var(--muted)">
        {{ filteredShaders.length }} / {{ shaderList.length }} materiales
      </span>
    </div>

    <div v-if="shaderSaveMsg" class="alert-ok" style="margin-bottom:10px">{{ shaderSaveMsg }}</div>
    <div v-if="shaderError" class="alert-err" style="margin-bottom:10px">{{ shaderError }}</div>
    <div v-if="shaderLoading" class="status">Cargando materiales .mtx...</div>

    <div v-else style="max-height:460px; overflow:auto">
      <table class="cmp-table">
        <thead>
          <tr>
            <th>Material (.mtx)</th>
            <th>Shader AMS 2</th>
            <th>Cull</th>
            <th>Fresnel</th>
            <th>Specular</th>
            <th>EnvMap</th>
            <th>MaxSpec</th>
            <th>Emissive</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="s in filteredShaders" :key="s.filename">
            <td>
              <code>{{ s.name }}</code>
              <div v-if="Object.keys(s.textures || {}).length" style="font-size:0.75em; opacity:0.6; max-width:200px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap">
                {{ Object.values(s.textures || {}).join(", ") }}
              </div>
            </td>
            <td>
              <select v-model="s.shader_key" @change="markShaderDirty(s.filename)" style="padding:4px 6px">
                <option v-for="sh in SHADERS" :key="sh" :value="sh">{{ sh }}</option>
              </select>
            </td>
            <td>
              <select v-model="s.cull" @change="markShaderDirty(s.filename)" style="padding:4px 6px">
                <option value="EBFCT_ANTICLOCKWISE">1 cara</option>
                <option value="EBFCT_NONE">Doble cara</option>
                <option value="EBFCT_CLOCKWISE">Invertida</option>
              </select>
            </td>
            <td><input type="number" step="0.05" style="width:68px; padding:4px" v-model.number="s.params.fresnelFactor" @input="markShaderDirty(s.filename)" /></td>
            <td><input type="number" step="0.05" style="width:68px; padding:4px" v-model.number="s.params.globalSpecularFactor" @input="markShaderDirty(s.filename)" /></td>
            <td><input type="number" step="0.05" style="width:68px; padding:4px" v-model.number="s.params.globalEMapFactor" @input="markShaderDirty(s.filename)" /></td>
            <td><input type="number" step="1" style="width:68px; padding:4px" v-model.number="s.params.maxSpecPower" @input="markShaderDirty(s.filename)" /></td>
            <td><input type="number" step="0.1" style="width:68px; padding:4px" v-model.number="s.params.globalSelfIlluminationFactor" @input="markShaderDirty(s.filename)" /></td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>
