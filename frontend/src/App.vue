<script setup>
import { reactive } from "vue";
import JobPanel from "./components/JobPanel.vue";
import ModSwapView from "./views/ModSwapView.vue";

const headerState = reactive({ modName: "", carName: "", kn5Name: "" });
</script>

<template>
  <header class="top">
    <div class="brand">
      <span class="mark"></span>
      KN5 → AMS 2
      <small>Reemplazo de modelos 3D para vehículos MOD de Automobilista 2</small>
    </div>
    <div v-if="headerState.modName || headerState.kn5Name" class="chip">
      <span v-if="headerState.carName">{{ headerState.carName }}</span>
      <span v-else-if="headerState.modName">{{ headerState.modName }}</span>
      <span v-if="headerState.kn5Name"> ← {{ headerState.kn5Name }}</span>
    </div>
  </header>
  <div class="layout-single">
    <main>
      <ModSwapView @summary="(s) => Object.assign(headerState, s)" />
    </main>
  </div>
  <JobPanel />
</template>
