<script setup lang="ts">
import { nextTick, ref } from "vue";
import {
  ApiError, confirmReconciliation, previewReconciliation,
  type ReconciliationCandidate, type ReconciliationProof, type TransferPlan,
} from "./api";

const props = defineProps<{
  planId: string;
  digest: string;
  operationId: string;
  requiresIndex: boolean;
  operationType: string;
}>();
const emit = defineEmits<{
  (event: "confirmed", plan: TransferPlan): void;
  (event: "session-expired"): void;
}>();
const globalId = ref("");
const issueIndex = ref("");
const checking = ref(false);
const error = ref("");
const proof = ref<ReconciliationProof>();
const resultHeading = ref<HTMLElement>();

function invalidate(): void {
  proof.value = undefined;
  error.value = "";
}

function candidate(): ReconciliationCandidate {
  return {
    digest: props.digest,
    target_global_id: globalId.value,
    ...(props.requiresIndex ? { target_issue_index: Number(issueIndex.value) } : {}),
  };
}

function showError(cause: unknown): void {
  proof.value = undefined;
  if (cause instanceof ApiError && cause.status === 401) {
    emit("session-expired");
    return;
  }
  error.value = cause instanceof ApiError
    ? cause.message
    : "Verification could not be completed. Refresh the plan before trying again.";
}

async function preview(): Promise<void> {
  if (checking.value) return;
  invalidate();
  checking.value = true;
  try {
    proof.value = await previewReconciliation(props.planId, props.operationId, candidate());
  } catch (cause) {
    showError(cause);
  } finally {
    checking.value = false;
  }
  if (proof.value) {
    await nextTick();
    resultHeading.value?.focus();
  }
}

async function confirm(): Promise<void> {
  if (!proof.value || checking.value) return;
  checking.value = true;
  try {
    const plan = await confirmReconciliation(
      props.planId, props.operationId, candidate(), proof.value.proof_digest,
    );
    emit("confirmed", plan);
  } catch (cause) {
    showError(cause);
  } finally {
    checking.value = false;
  }
}
</script>

<template>
  <details class="reconciliation">
    <summary>Verify an existing target</summary>
    <p>Find the object independently in Gitea and enter its native ID. Matching content alone is insufficient to identify it.</p>
    <form :aria-busy="checking" @submit.prevent="preview">
      <label>
        {{ operationType === 'push_git_ref' ? 'Target repository global ID' : 'Target global ID' }}
        <input v-model.trim="globalId" inputmode="numeric" pattern="[1-9][0-9]{0,18}"
          :disabled="checking" required @input="invalidate">
      </label>
      <label v-if="requiresIndex">
        Repository issue number
        <input v-model.trim="issueIndex" inputmode="numeric" pattern="[1-9][0-9]{0,15}"
          :disabled="checking" required @input="invalidate">
      </label>
      <button type="submit" :disabled="checking">Check target</button>
    </form>
    <p v-if="checking" role="status">Checking the live target…</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <section v-if="proof">
      <h5 ref="resultHeading" tabindex="-1">Verified live target</h5>
      <dl>
        <dt>Instance</dt><dd>{{ proof.target_instance_key }}</dd>
        <dt>Repository</dt><dd>{{ proof.target_repository_scope }}</dd>
        <dt>Global ID</dt><dd>{{ proof.target_global_id }}</dd>
        <template v-if="proof.target_issue_index !== null"><dt>Issue number</dt><dd>{{ proof.target_issue_index }}</dd></template>
        <template v-if="proof.parent_global_id"><dt>Parent global ID</dt><dd>{{ proof.parent_global_id }}</dd></template>
        <template v-if="proof.author_login"><dt>Mapped author</dt><dd>{{ proof.author_login }}</dd></template>
        <template v-if="proof.native_created_at"><dt>Native creation time</dt><dd>{{ proof.native_created_at }}</dd></template>
        <dt>Origin</dt><dd><code>{{ proof.origin_id }}</code></dd>
        <dt>Verified values</dt><dd><pre>{{ JSON.stringify(proof.facts, null, 2) }}</pre></dd>
      </dl>
      <p>Confirmation checks Gitea again and records the result locally.</p>
      <button type="button" :disabled="checking" @click="confirm">Confirm verified outcome</button>
    </section>
  </details>
</template>

<style scoped>
.reconciliation { grid-column: 1 / -1; margin-block: 0.6rem; }
form { display: flex; flex-wrap: wrap; align-items: end; gap: 0.75rem; }
label { display: grid; gap: 0.3rem; }
dd { margin-inline-start: 0; overflow-wrap: anywhere; }
dt { font-weight: 600; }
pre { white-space: pre-wrap; }
</style>
