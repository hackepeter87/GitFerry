<script setup lang="ts">
import InventoryPanel from "./InventoryPanel.vue";
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import {
  ApiError,
  cancelSourceExport,
  createSourceExport,
  getSourceExport,
  listSourceExportRecipients,
  listSourceExports,
  listPackageReceipts,
  queueSourceExport,
  sourceExportDownloadUrl,
  type BrowseEntry,
  type ConnectionProfile,
  type SourceExportJob,
  type SourceExportRecipient,
  type SourceExportRequest,
  type PackageReceipt,
} from "./api";

const props = defineProps<{
  sourceProfile?: ConnectionProfile;
  selectedRepositories: Map<string, BrowseEntry>;
}>();
const emit = defineEmits<{ (event: "session-expired"): void }>();

const recipients = ref<SourceExportRecipient[]>([]);
const jobs = ref<SourceExportJob[]>([]);
const receipts = ref<PackageReceipt[]>([]);
const mode = ref<"first-import" | "return">("first-import");
const selectedForwardPackage = ref("");
const recipientKey = ref("");
const reviewedInventory = ref<{ inventory_id: string; digest: string } | null>(null);
const includeMetadata = ref(true);
const returnMetadata = ref(false);
const includeMembers = ref(false);
const includeLfs = ref(false);
const includeWiki = ref(false);
const includeLabels = ref(false);
const includeAttachments = ref(false);
const includeReleases = ref(false);
const loading = ref(true);
const saving = ref(false);
const message = ref("");
const error = ref("");
const activePolls = new Set<string>();
const pendingExportId = ref(sessionStorage.getItem("gitferry_pending_export_id") ?? "");
const pendingRequestJson = ref(sessionStorage.getItem("gitferry_pending_export_request") ?? "");
let disposed = false;

const availableRecipients = computed(() => recipients.value.filter((item) => item.instance_key !== props.sourceProfile?.instance_key));
const readyForwardPackages = computed(() => receipts.value.filter((item) => item.target_instance_key === props.sourceProfile?.instance_key));
const selectedForward = computed(() => readyForwardPackages.value.find((item) => item.package_id === selectedForwardPackage.value));
const selectedCount = computed(() => props.selectedRepositories.size);
const canCreate = computed(() => Boolean(props.sourceProfile && recipientKey.value && selectedCount.value && (mode.value === "return" ? selectedForward.value : reviewedInventory.value) && !saving.value));

onMounted(load);
onUnmounted(() => { disposed = true; });
watch(() => props.sourceProfile?.instance_key, () => {
  reviewedInventory.value = null;
  if (!availableRecipients.value.some((item) => item.instance_key === recipientKey.value)) recipientKey.value = "";
});
watch(includeMetadata, (enabled) => {
  if (!enabled) includeAttachments.value = false;
});
watch(mode, (value) => {
  reviewedInventory.value = null;
  if (value === "first-import") selectedForwardPackage.value = "";
});

async function load(): Promise<void> {
  loading.value = true; error.value = "";
  try {
    const [recipientValues, jobValues, packageValues] = await Promise.all([listSourceExportRecipients(), listSourceExports(), listPackageReceipts()]);
    if (disposed) return;
    recipients.value = recipientValues;
    jobs.value = jobValues;
    receipts.value = packageValues;
    for (const job of jobValues) schedulePoll(job);
  } catch (cause) { handleError(cause, "Source exports could not be loaded."); }
  finally { if (!disposed) loading.value = false; }
}

function makeRequest(): SourceExportRequest | null {
  const profile = props.sourceProfile;
  if (!profile || !recipientKey.value || !selectedCount.value) return null;
  const repositories = [...props.selectedRepositories.values()].map((entry) => ({
    repository: entry.repository ?? entry.name ?? "",
    global_id: String(entry.id),
  })).sort((a, b) => a.repository.localeCompare(b.repository));
  if (repositories.some((entry) => !entry.repository || !entry.global_id)) return null;
  if (mode.value === "return") {
    if (!selectedForward.value) return null;
    return {
      version: returnMetadata.value ? 6 : 5,
      mode: "return",
      forward_package_id: selectedForward.value.package_id,
      forward_package_digest: selectedForward.value.digest_sha256,
      source_instance_key: profile.instance_key,
      source_profile_revision: profile.revision,
      recipient_instance_key: recipientKey.value,
      repositories,
      include_metadata: returnMetadata.value,
      include_members: false,
    };
  }
  if (!reviewedInventory.value) return null;
  const includeNative = includeLfs.value || includeWiki.value;
  const includePortableMetadata = includeLabels.value || includeAttachments.value || includeReleases.value;
  return {
    mode: "first-import",
    version: includePortableMetadata ? 4 : includeNative ? 3 : 2,
    inventory_id: reviewedInventory.value.inventory_id,
    inventory_digest: reviewedInventory.value.digest,
    source_instance_key: profile.instance_key,
    source_profile_revision: profile.revision,
    recipient_instance_key: recipientKey.value,
    repositories,
    include_metadata: includeMetadata.value,
    include_members: includeMembers.value,
    ...(includeNative || includePortableMetadata
      ? { include_lfs: includeLfs.value, include_wiki: includeWiki.value }
      : {}),
    ...(includePortableMetadata
      ? {
          include_labels: includeLabels.value,
          include_attachments: includeAttachments.value,
          include_releases: includeReleases.value,
          include_release_assets: includeReleases.value,
        }
      : {}),
  };
}

async function createAndQueue(): Promise<void> {
  const request = makeRequest();
  if (!request || saving.value) return;
  saving.value = true; error.value = ""; message.value = "";
  const requestJson = JSON.stringify(request);
  const exportId = pendingRequestJson.value === requestJson && pendingExportId.value
    ? pendingExportId.value : `export-${crypto.randomUUID()}`;
  pendingExportId.value = exportId;
  pendingRequestJson.value = requestJson;
  try {
    sessionStorage.setItem("gitferry_pending_export_id", exportId);
    sessionStorage.setItem("gitferry_pending_export_request", requestJson);
    const queued = await createSourceExport(exportId, request);
    clearPending();
    upsert(queued); schedulePoll(queued);
    message.value = `Export ${queued.export_id} was queued.`;
  } catch (cause) {
    if (cause instanceof ApiError && cause.status === 401) { emit("session-expired"); return; }
    // The ID is deterministic for this attempt; reload can discover a job after a lost response.
    await reloadJobs();
    error.value = cause instanceof ApiError ? cause.message : "The source export could not be queued.";
  } finally { saving.value = false; }
}

function clearPending(): void {
  pendingExportId.value = "";
  pendingRequestJson.value = "";
  sessionStorage.removeItem("gitferry_pending_export_id");
  sessionStorage.removeItem("gitferry_pending_export_request");
}

async function start(job: SourceExportJob): Promise<void> {
  if (saving.value || !["prepared", "failed", "cancelled"].includes(job.status)) return;
  saving.value = true; error.value = "";
  try { const queued = await queueSourceExport(job.export_id); upsert(queued); schedulePoll(queued); }
  catch (cause) { handleError(cause, "The source export could not be queued."); }
  finally { saving.value = false; }
}

async function cancel(job: SourceExportJob): Promise<void> {
  if (saving.value || (job.status !== "queued" && job.status !== "running") || job.cancel_requested) return;
  saving.value = true; error.value = "";
  try { const cancelled = await cancelSourceExport(job.export_id); upsert(cancelled); schedulePoll(cancelled); }
  catch (cause) { handleError(cause, "The source export could not be cancelled."); }
  finally { saving.value = false; }
}

async function reloadJobs(): Promise<void> {
  try { const values = await listSourceExports(); jobs.value = values; values.forEach(schedulePoll); }
  catch (cause) { handleError(cause, "Saved source exports could not be refreshed."); }
}

function upsert(job: SourceExportJob): void {
  const index = jobs.value.findIndex((item) => item.export_id === job.export_id);
  if (index < 0) jobs.value = [job, ...jobs.value]; else jobs.value[index] = job;
}

function schedulePoll(job: SourceExportJob): void {
  if ((job.status !== "queued" && job.status !== "running") || activePolls.has(job.export_id)) return;
  activePolls.add(job.export_id);
  let attempts = 0;
  const poll = async (): Promise<void> => {
    if (disposed || attempts++ >= 40) { activePolls.delete(job.export_id); return; }
    try {
      const next = await getSourceExport(job.export_id);
      if (disposed) return;
      upsert(next);
      if (next.status === "queued" || next.status === "running") window.setTimeout(poll, 1500);
      else activePolls.delete(job.export_id);
    } catch (cause) { activePolls.delete(job.export_id); handleError(cause, "Export status could not be refreshed."); }
  };
  window.setTimeout(poll, 1200);
}

function handleError(cause: unknown, fallback: string): void {
  if (cause instanceof ApiError && cause.status === 401) { emit("session-expired"); return; }
  error.value = cause instanceof ApiError ? cause.message : fallback;
}

function formatSize(size: number | null): string {
  if (size === null) return "Unknown size";
  if (size < 1024) return `${size} bytes`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KiB`;
  return `${(size / 1024 / 1024).toFixed(1)} MiB`;
}
</script>

<template>
  <section class="exports-panel" aria-labelledby="source-export-title">
    <div class="connections-heading">
      <div><p class="kicker">Export repositories</p><h3 id="source-export-title">Create a source export</h3><p class="supporting">Save selected repositories in an archive for the chosen recipient.</p></div>
      <button type="button" :disabled="loading || saving" @click="load">Refresh exports</button>
    </div>
    <p v-if="error" class="alert" role="alert">{{ error }}</p>
    <p v-if="message" class="status-line" role="status">{{ message }}</p>
    <p class="supporting">Current selection: {{ selectedCount }} repositories. Source profile revision {{ sourceProfile?.revision ?? "—" }} is captured in the immutable request.</p>
    <fieldset class="export-mode">
      <legend>Transfer direction</legend>
      <label><input v-model="mode" type="radio" name="transfer-direction" value="first-import" :disabled="saving"> Create a first-import package</label>
      <label><input v-model="mode" type="radio" name="transfer-direction" value="return" :disabled="saving"> Return selected Git changes from an admitted package</label>
    </fieldset>
    <label for="export-recipient">Recipient registration</label>
    <select id="export-recipient" v-model="recipientKey" :disabled="loading || saving || !availableRecipients.length">
      <option value="">Select a recipient registration</option>
      <option v-for="recipient in availableRecipients" :key="recipient.instance_key" :value="recipient.instance_key">{{ recipient.display_name }} ({{ recipient.installation_marker }})</option>
    </select>
    <p v-if="!availableRecipients.length" class="empty">No other local recipient registrations are available. Registrations may be unapproved or offline; export only requires a local registration.</p>
    <template v-if="mode === 'return'">
      <label for="forward-package">Admitted forward package</label>
      <select id="forward-package" v-model="selectedForwardPackage" :disabled="loading || saving || !readyForwardPackages.length">
        <option value="">Select an admitted package</option>
        <option v-for="receipt in readyForwardPackages" :key="receipt.package_id" :value="receipt.package_id">{{ receipt.package_id }} (local file {{ receipt.package_ref }})</option>
      </select>
      <p class="supporting">Only locally received and validated package receipts are offered. The package digest and repository mappings remain local facts.</p>
      <p v-if="selectedForward" class="supporting">Forward digest: <code>{{ selectedForward.digest_sha256 }}</code>.</p>
      <label><input v-model="returnMetadata" type="checkbox" :disabled="saving"> Include supported metadata changes</label>
      <p class="supporting">A confirmed forward import is required. This includes supported issue, comment, label, attachment, release and release file changes from the forward selection. Deletions and attachment replacements are outside this return.</p>
    </template>
    <fieldset v-if="mode === 'first-import'" class="export-options">
      <legend>Archive contents</legend>
      <label><input v-model="includeMetadata" type="checkbox" :disabled="saving"> Include issues and normal comments</label>
      <label><input v-model="includeMembers" type="checkbox" :disabled="saving"> Include membership records</label>
      <label><input v-model="includeLfs" type="checkbox" :disabled="saving"> Include Git LFS objects</label>
      <label><input v-model="includeWiki" type="checkbox" :disabled="saving"> Include native wiki history</label>
      <label><input v-model="includeLabels" type="checkbox" :disabled="saving"> Include labels and issue label assignments</label>
      <label><input v-model="includeAttachments" type="checkbox" :disabled="saving || !includeMetadata"> Include issue and comment attachments</label>
      <label><input v-model="includeReleases" type="checkbox" :disabled="saving"> Include releases and release assets</label>
      <p class="supporting">Assets are copied as verified package payloads. Existing same-name labels or assets require a compatible stable mapping; omission never deletes target content. Release authors require an explicit local identity binding. Historical native creation times are recorded but cannot be restored by the regular create APIs.</p>
      <p class="supporting">LFS includes standard pointers and same-origin objects only. Native wiki export requires a populated native wiki; empty, disabled, or uninitialized wikis block the request. There is no automatic return or merge. Membership records are proposals; target identities and permissions need local approval.</p>
    </fieldset>
    <InventoryPanel v-if="sourceProfile && mode === 'first-import'" :source-profile="sourceProfile" :selected-repositories="selectedRepositories" :include-metadata="includeMetadata" :include-members="includeMembers" :include-lfs="includeLfs" :include-wiki="includeWiki" :include-labels="includeLabels" :include-attachments="includeAttachments" :include-releases="includeReleases" @reviewed="reviewedInventory = $event" @session-expired="emit('session-expired')" />
    <p v-if="mode === 'first-import' && !reviewedInventory" class="supporting">Inspect and review the current inventory before queueing an export.</p>
    <button class="primary" type="button" :disabled="!canCreate" @click="createAndQueue">{{ saving ? "Queueing export…" : "Create and queue export" }}</button>

    <div class="saved-exports" aria-labelledby="saved-exports-title">
      <h3 id="saved-exports-title">Saved exports</h3>
      <p v-if="loading" class="status-line" role="status">Loading saved exports…</p>
      <p v-else-if="!jobs.length" class="empty">No source exports have been prepared.</p>
      <ul v-else class="export-list">
        <li v-for="job in jobs" :key="job.export_id">
          <div><strong>{{ job.export_id }}</strong><span class="export-status" :data-status="job.status">{{ job.status === "prepared" ? "prepared, not queued" : job.status }}</span></div>
          <p class="supporting">{{ job.request.repositories.length }} repositories · {{ job.request.source_instance_key }} → {{ job.request.recipient_instance_key }}</p>
          <p v-if="job.status === 'running' && job.cancel_requested" class="status-line" role="status">Cancellation requested</p>
          <p v-else-if="job.status === 'running' && job.publish_started" class="status-line" role="status">Publishing verified archive</p>
          <p v-if="job.error_code === 'export-signing-unavailable'" class="alert">Signing is unavailable. Configure the local signing key or create a new export to replace a legacy download.</p>
          <p v-else-if="job.error_code === 'export-storage-insufficient'" class="alert" role="alert">
            {{ job.capture_status === "captured"
              ? "The export archive needs more space. The captured files are saved."
              : "The source capture needs more space." }}
            Free space in the work storage, then retry this export.
          </p>
          <p v-else-if="job.error_code === 'export-storage-unavailable'" class="alert" role="alert">GitFerry could not check the export storage. Check that the work storage is mounted and writable, then retry this export.</p>
          <p v-else-if="job.error_code === 'export-git-storage-failed'" class="alert" role="alert">Git reported a storage capacity failure. Check the work storage and source Gitea before retrying.</p>
          <p v-else-if="job.error_code" class="alert">Export failed: {{ job.error_code }}</p>
          <button v-if="job.status === 'prepared' || job.status === 'failed' || job.status === 'cancelled'" type="button" :disabled="saving" @click="start(job)">{{ job.status === "failed" ? "Retry this export" : job.status === "cancelled" ? "Resume this export" : "Start export" }}</button>
          <button v-else-if="(job.status === 'queued' || job.status === 'running') && !job.cancel_requested && !job.publish_started" type="button" :disabled="saving" @click="cancel(job)">Cancel export</button>
          <template v-if="job.status === 'ready'">
            <p class="supporting">SHA-256: <code>{{ job.archive_sha256 }}</code> · {{ formatSize(job.archive_size) }}</p>
            <p v-if="job.signer_key_id" class="supporting">Signer: <code>{{ job.signer_key_id }}</code></p>
            <p v-if="job.signer_key_id === null" class="supporting">This saved archive predates signing. Create a new signed export.</p>
            <a v-else :href="sourceExportDownloadUrl(job.export_id)">Download archive</a>
          </template>
        </li>
      </ul>
    </div>
  </section>
</template>

<style scoped>
.exports-panel { margin-top: 1.5rem; padding: 1.25rem; border: .0625rem solid #c6d2c8; background: #f8faf7; }
.exports-panel h3 { margin-top: 0; }
.exports-panel select { width: 100%; min-height: 2.9rem; margin: .35rem 0 1rem; padding: .65rem .75rem; border: .0625rem solid #829187; border-radius: .25rem; background: #fff; color: #18221c; }
.export-options { display: grid; gap: .6rem; margin: 1rem 0; padding: .75rem 1rem; border: .0625rem solid #d0d7cf; }
.export-options legend { padding: 0 .25rem; font-weight: 750; }
.export-options label { display: flex; gap: .5rem; align-items: center; }
.export-options input { width: auto; min-height: auto; }
.saved-exports { margin-top: 1.5rem; padding-top: 1rem; border-top: .0625rem solid #ccd4cd; }
.export-list { display: grid; gap: .75rem; margin: 0; padding: 0; list-style: none; }
.export-list li { padding: .8rem; border: .0625rem solid #d0d7cf; background: #fff; }
.export-list strong { overflow-wrap: anywhere; }
.export-status { margin-left: .75rem; color: #315d43; font-size: .8rem; font-weight: 750; text-transform: capitalize; }
.export-status[data-status="failed"] { color: #8d3b27; }
.export-list .alert { margin: .7rem 0; }
code { display: inline; overflow-wrap: anywhere; }
</style>
