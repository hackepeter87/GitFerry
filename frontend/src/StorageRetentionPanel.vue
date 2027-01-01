<script setup lang="ts">
import { onMounted, ref } from "vue";
import {
  ApiError, cleanupStorageRetention, getStorageStatus, releaseReadyArchive,
  type ArchiveReleaseResult, type StorageRetentionReport, type StorageStatus,
} from "./api";

const emit = defineEmits<{ (event: "session-expired"): void }>();
const busy = ref(false);
const error = ref("");
const report = ref<StorageRetentionReport>();
const storage = ref<StorageStatus>();
const releaseId = ref("");
const releaseResult = ref<ArchiveReleaseResult>();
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

async function releaseArchive(): Promise<void> {
  const uploadId = releaseId.value.trim();
  if (!uploadId || !window.confirm(`Release the redundant ZIP for ${uploadId}?`)) return;
  busy.value = true;
  error.value = "";
  releaseResult.value = undefined;
  try {
    releaseResult.value = await releaseReadyArchive(uploadId);
    await observeStorage();
  } catch (cause) {
    if (cause instanceof ApiError && cause.status === 401) emit("session-expired");
    else error.value = cause instanceof ApiError
      ? cause.message : "The redundant archive could not be released.";
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <section class="storage-retention" aria-labelledby="retention-title">
    <h2 id="retention-title">Package storage and cleanup</h2>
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
      <p v-if="storage.transfer_storage_limit_bytes != null">
        Transfer filesystem occupancy limit {{ formatBytes(storage.transfer_storage_limit_bytes) }}.
      </p>
    </template>
    <p>Remove incomplete upload parts older than one day, where local ownership can be verified.</p>
    <button type="button" :disabled="busy" @click="cleanup">
      {{ busy ? "Cleaning up…" : "Clean up expired uploads" }}
    </button>
    <form class="release-form" @submit.prevent="releaseArchive">
      <p>Release a redundant ZIP after its package is admitted and the saved evidence is verified.</p>
      <label for="release-upload-id">Ready upload ID</label>
      <input id="release-upload-id" v-model="releaseId" required :disabled="busy" autocomplete="off">
      <button type="submit" :disabled="busy || !releaseId.trim()">Release redundant ZIP</button>
    </form>
    <p v-if="releaseResult?.status === 'released'" role="status">
      Archive release confirmed. {{ formatBytes(releaseResult.removed_archive_bytes) }} of ZIP data removed by this action.
    </p>
    <p v-else-if="releaseResult?.status === 'blocked'" role="status">
      {{ releaseResult.reason === "recovery-evidence-protected"
        ? "Recovery evidence is protected while a transfer needs it."
        : "This upload is not eligible. The verified package must be admitted and the upload must be at least one day old." }}
    </p>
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
.release-form { margin-top: 1rem; }
</style>
