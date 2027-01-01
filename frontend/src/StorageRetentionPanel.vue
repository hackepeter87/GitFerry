<script setup lang="ts">
import { onMounted, ref } from "vue";
import {
  ApiError, cleanupStorageRetention, getStorageStatus, type StorageRetentionReport,
  type StorageStatus,
} from "./api";

const emit = defineEmits<{ (event: "session-expired"): void }>();
const busy = ref(false);
const error = ref("");
const report = ref<StorageRetentionReport>();
const storage = ref<StorageStatus>();
const observationError = ref("");
const reasons: Record<string, string> = {
  "ownership-unproven": "Ownership could not be verified",
  "cleanup-failed": "Cleanup failed",
  "state-changed": "Upload state changed",
  "part-unavailable": "Upload part is unavailable",
};
const size = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });
function formatBytes(bytes: number): string {
  const gib = 1024 ** 3;
  return bytes >= gib ? `${size.format(bytes / gib)} GiB` : `${size.format(bytes / (1024 ** 2))} MiB`;
}

async function observeStorage(): Promise<void> {
  try {
    storage.value = await getStorageStatus();
    observationError.value = "";
  } catch (cause) {
    storage.value = undefined;
    if (cause instanceof ApiError && cause.status === 401) emit("session-expired");
    else observationError.value = "Storage availability could not be read.";
  }
}

onMounted(observeStorage);

async function cleanup(): Promise<void> {
  if (!window.confirm("Remove eligible incomplete upload parts that are more than one day old?")) return;
  busy.value = true;
  error.value = "";
  report.value = undefined;
  try {
    report.value = await cleanupStorageRetention();
    await observeStorage();
  } catch (cause) {
    if (cause instanceof ApiError && cause.status === 401) {
      emit("session-expired");
    } else {
      error.value = cause instanceof ApiError
        ? cause.message
        : "Storage cleanup failed. Check local storage before retrying.";
    }
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <section class="storage-retention" aria-labelledby="retention-title">
    <h2 id="retention-title">Expired upload cleanup</h2>
    <p v-if="observationError" role="alert">{{ observationError }}</p>
    <template v-if="storage">
      <p v-if="storage.isolated_data_mount">Transfer storage is on a separate filesystem from SQLite state.</p>
      <ul aria-label="Filesystem capacity">
        <li v-for="volume in storage.filesystems" :key="volume.roles.join(', ')">
          {{ volume.roles.join(", ") }} · {{ formatBytes(volume.available_bytes) }} available,
          {{ formatBytes(volume.occupied_bytes) }} occupied of {{ formatBytes(volume.capacity_bytes) }}
        </li>
      </ul>
      <p>Upload limit {{ formatBytes(storage.maximum_upload_bytes) }}. Space checks reserve at least
        {{ formatBytes(storage.minimum_reserve_bytes) }} or {{ storage.reserve_percent }}% of estimated growth,
        whichever is greater. {{ storage.archive_evidence_records }} saved archive verification records.</p>
    </template>
    <p>Remove incomplete upload parts older than one day, where local ownership can be verified.</p>
    <button type="button" :disabled="busy" @click="cleanup">
      {{ busy ? "Cleaning up…" : "Clean up expired uploads" }}
    </button>
    <p v-if="error" role="alert" class="alert">{{ error }}</p>
    <div v-if="report" role="status">
      <p>{{ report.removed.length }} removed, {{ report.protected }} protected, {{ report.failures.length }} kept after safety checks.</p>
      <ul v-if="report.failures.length">
        <li v-for="failure in report.failures" :key="failure.upload_id">
          {{ failure.upload_id }} — {{ reasons[failure.reason] ?? "Cleanup could not be completed" }}
        </li>
      </ul>
    </div>
  </section>
</template>

<style scoped>
.storage-retention { margin-top: 1rem; padding: 1rem; border: 1px solid #c6d2c8; }
.storage-retention p { max-width: 48rem; }
</style>
