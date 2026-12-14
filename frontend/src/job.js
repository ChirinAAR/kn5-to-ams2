// Background job poller over /api/job (used by ModSwapView).
import { reactive } from "vue";
import { api } from "./api.js";

export const job = reactive({ visible: false, title: "", running: false, failed: false, log: "", result: null });

let since = 0, timer = null, onDone = null;

export async function runJob(action, extra = {}, done = null) {
  try {
    await api("/api/job", { action, ...extra });
  } catch (e) {
    alert(e.message);
    return;
  }
  since = 0;
  onDone = done;
  Object.assign(job, {
    visible: true,
    title: action === "swap_mod_3d" ? "Reemplazando 3D del Mod..." : action.replace(/_/g, " "),
    running: true,
    failed: false,
    log: "",
    result: null,
  });
  poll();
}

async function poll() {
  clearTimeout(timer);
  try {
    const j = await api("/api/job?since=" + since);
    if (j.log.length) {
      job.log += j.log.join("\n") + "\n";
      since += j.log.length;
    }
    job.running = j.running;
    job.failed = !!j.error;
    job.result = j.result || null;
    if (j.running) {
      timer = setTimeout(poll, 550);
      return;
    }
    if (j.error && j.trace) job.log += "\n" + j.trace;
    const cb = onDone;
    onDone = null;
    if (cb) await cb(j);
  } catch (e) {
    job.running = false;
    job.failed = true;
    job.log += "\nERROR de conexión: " + e.message + "\n";
  }
}
