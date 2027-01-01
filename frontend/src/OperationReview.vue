<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { ApiError, getOperationEvidence, type OperationReview, type PlanOperation, type PlanPreview } from "./api";

const props = defineProps<{ planId: string; operation: PlanOperation; preview?: PlanPreview | null }>();
const emit = defineEmits<{ (event: "session-expired"): void }>();
const details = ref<OperationReview>();
const loading = ref(false);
const error = ref("");
const open = ref(false);
let requestGeneration = 0;
onBeforeUnmount(() => { requestGeneration++; });
watch(
  () => props.preview && ["passed", "blocked"].includes(props.preview.status)
    ? props.preview.generation : null,
  (generation) => { if (generation !== null && open.value) void refresh(); },
);

const baseline = computed(() => {
  const intent = props.operation.intent ?? {};
  if (typeof intent.ref === "string" && "old_oid" in intent) {
    return { ref: intent.ref, object_id: intent.old_oid };
  }
  if (props.operation.baseline?.values) return props.operation.baseline.values;
  if (intent.expected && typeof intent.expected === "object") return intent.expected;
  if (typeof intent.expected_body === "string") return { body: intent.expected_body };
  return null;
});

const desired = computed(() => {
  const intent = props.operation.intent ?? {};
  if (typeof intent.ref === "string" && typeof intent.new_oid === "string") {
    return { ref: intent.ref, object_id: intent.new_oid };
  }
  if (intent.values && typeof intent.values === "object") return intent.values;
  const fields = ["body", "name", "size", "sha256", "label_origin_ids", "role", "permission"];
  return Object.fromEntries(fields.filter((key) => key in intent).map((key) => [key, intent[key]]));
});

function format(value: unknown): string {
  return JSON.stringify(value, null, 2);
}

async function refresh(): Promise<void> {
  const generation = ++requestGeneration;
  loading.value = true;
  error.value = "";
  try {
    const recorded = await getOperationEvidence(props.planId, props.operation.operation_id);
    if (generation === requestGeneration) details.value = recorded;
  } catch (cause) {
    if (generation !== requestGeneration) return;
    details.value = undefined;
    if (cause instanceof ApiError && cause.status === 401) emit("session-expired");
    else error.value = "Recorded details could not be loaded.";
  } finally {
    if (generation === requestGeneration) loading.value = false;
  }
}
</script>

<template>
  <details class="operation-review" @toggle="(event) => {
    open = (event.currentTarget as HTMLDetailsElement).open;
    if (open) refresh();
  }">
    <summary>Origin and comparison</summary>
    <p v-if="loading" role="status">Reading locally recorded evidence…</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <dl v-if="details">
      <template v-if="details.origin">
        <dt>Origin</dt><dd>{{ details.origin.instance }} · {{ details.origin.repository }} · ID {{ details.origin.global_id }}</dd>
      </template>
      <dt>Target mapping</dt>
      <dd v-if="details.target">{{ details.target.instance }} · {{ details.target.repository }} · ID {{ details.target.global_id }}<span v-if="details.target.issue_index !== null"> · issue #{{ details.target.issue_index }}</span></dd>
      <dd v-else>No target object is confirmed for this origin.</dd>
      <template v-if="details.parent">
        <dt>Parent origin</dt><dd><code>{{ details.parent.origin_id }}</code></dd>
        <template v-if="details.parent.target_global_id">
          <dt>Mapped parent ID</dt><dd>{{ details.parent.target_global_id }}</dd>
        </template>
      </template>
      <dt>Original baseline</dt><dd v-if="baseline"><pre>{{ format(baseline) }}</pre></dd>
      <dd v-else>No comparison baseline for this operation.</dd>
      <template v-if="Object.keys(desired ?? {}).length">
        <dt>Desired values</dt><dd><pre>{{ format(desired) }}</pre></dd>
      </template>
      <dt>Last recorded target observation</dt>
      <dd v-if="details.observation">
        <time :datetime="details.observation.created_at">{{ details.observation.created_at }}</time>
        <pre>{{ format(details.observation.facts) }}</pre>
      </dd>
      <dd v-else>No target values have been recorded for this operation.</dd>
      <template v-if="details.reconciliation">
        <dt>Confirmed by explicit reconciliation</dt>
        <dd><time :datetime="details.reconciliation.created_at">{{ details.reconciliation.created_at }}</time></dd>
      </template>
    </dl>
  </details>
</template>

<style scoped>
.operation-review { grid-column: 1 / -1; margin-block: 0.6rem; }
dd { margin-inline-start: 0; overflow-wrap: anywhere; }
dt { font-weight: 600; }
pre { white-space: pre-wrap; }
</style>
