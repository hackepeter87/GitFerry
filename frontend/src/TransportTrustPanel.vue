<script setup lang="ts">
import { onMounted, ref } from "vue";

import {
  addTransportTrustLegacyException,
  addTransportTrustSigner,
  ApiError,
  getTransportTrust,
  revokeTransportTrustSigner,
  type TransportTrustDocument,
  type TransportTrustPurpose,
} from "./api";

const emit = defineEmits<{ (event: "session-expired"): void }>();
const trust = ref<TransportTrustDocument>({ signers: [], legacy: [] });
const purpose = ref<TransportTrustPurpose>("provision");
const publicKey = ref("");
const legacyHash = ref("");
const busy = ref(false);
const loading = ref(true);
const error = ref("");
const notice = ref("");

onMounted(() => { void load(); });

async function load(): Promise<void> {
  loading.value = true;
  error.value = "";
  try { trust.value = await getTransportTrust(); }
  catch (cause) { handleError(cause, "Transport trust settings could not be loaded."); }
  finally { loading.value = false; }
}

async function addSigner(): Promise<void> {
  const key = publicKey.value.trim();
  if (!/^[A-Za-z0-9+/]{43}=$/.test(key)) {
    error.value = "Enter a base64 encoded raw Ed25519 public key (32 bytes).";
    return;
  }
  await update(() => addTransportTrustSigner({ purpose: purpose.value, public_key: key }), "Public signer key added.");
  if (!error.value) publicKey.value = "";
}

async function addLegacy(): Promise<void> {
  const hash = legacyHash.value.trim().toLowerCase();
  if (!/^[a-f0-9]{64}$/.test(hash)) {
    error.value = "Enter the exact archive SHA-256 as 64 hexadecimal characters.";
    return;
  }
  await update(() => addTransportTrustLegacyException({ archive_sha256: hash, purpose: purpose.value }), "Legacy archive exception added.");
  if (!error.value) legacyHash.value = "";
}

async function revoke(keyId: string, signerPurpose: TransportTrustPurpose): Promise<void> {
  if (!window.confirm(`Revoke public signer ${keyId} for ${signerPurpose}?`)) return;
  await update(() => revokeTransportTrustSigner(keyId, signerPurpose), "Signer revoked.");
}

async function update(action: () => Promise<unknown>, success: string): Promise<void> {
  busy.value = true;
  error.value = "";
  notice.value = "";
  try { await action(); trust.value = await getTransportTrust(); notice.value = success; }
  catch (cause) { handleError(cause, "Transport trust could not be updated."); }
  finally { busy.value = false; }
}

function handleError(cause: unknown, fallback: string): void {
  if (cause instanceof ApiError && cause.status === 401) { emit("session-expired"); return; }
  error.value = cause instanceof ApiError && cause.message ? cause.message : fallback;
}
</script>

<template>
  <section class="transport-trust-panel" aria-labelledby="transport-trust-title">
    <div class="trust-heading">
      <div>
        <p class="kicker">Archive verification</p>
        <h2 id="transport-trust-title">Transport trust</h2>
        <p class="supporting">Manage public signer keys and exact archive exceptions separately for provision and return packages.</p>
      </div>
      <button type="button" :disabled="loading || busy" @click="load">Refresh trust settings</button>
    </div>
    <p v-if="error" class="alert" role="alert">{{ error }}</p>
    <p v-if="notice" class="notice" role="status">{{ notice }}</p>
    <p v-if="loading" class="status-line" role="status">Loading transport trust settings…</p>
    <template v-else>
      <label for="trust-purpose">Package purpose</label>
      <select id="trust-purpose" v-model="purpose" :disabled="busy">
        <option value="provision">Provision</option>
        <option value="return">Return</option>
      </select>

      <div class="trust-forms">
        <form class="trust-box" @submit.prevent="addSigner">
          <h3>Add public signer key</h3>
          <label for="trust-public-key">Raw Ed25519 public key (base64)</label>
          <input id="trust-public-key" v-model="publicKey" autocomplete="off" spellcheck="false" :disabled="busy" />
          <p class="supporting">Only the public key belongs here. Never enter a private signing key or token.</p>
          <button type="submit" :disabled="busy">Add signer</button>
        </form>
        <form class="trust-box" @submit.prevent="addLegacy">
          <h3>Allow one legacy archive</h3>
          <label for="trust-legacy-hash">Exact archive SHA-256</label>
          <input id="trust-legacy-hash" v-model="legacyHash" inputmode="text" autocomplete="off" spellcheck="false" maxlength="64" :disabled="busy" />
          <p class="supporting">This exception applies only to the exact archive digest and selected purpose.</p>
          <button type="submit" :disabled="busy">Add archive exception</button>
        </form>
      </div>

      <section class="trust-list" aria-labelledby="trust-signers-title">
        <h3 id="trust-signers-title">Public signer keys</h3>
        <p v-if="!trust.signers.length" class="empty">No public signer keys are registered.</p>
        <ul v-else>
          <li v-for="signer in trust.signers" :key="`${signer.purpose}:${signer.key_id}`">
            <div><strong>{{ signer.key_id }}</strong><span> · {{ signer.purpose }} · {{ signer.status }}</span><code>{{ signer.public_key }}</code></div>
            <button v-if="signer.status === 'approved'" type="button" :disabled="busy" @click="revoke(signer.key_id, signer.purpose)">Revoke {{ signer.key_id }}</button>
          </li>
        </ul>
      </section>
      <section class="trust-list" aria-labelledby="trust-legacy-title">
        <h3 id="trust-legacy-title">Legacy archive exceptions</h3>
        <p v-if="!trust.legacy.length" class="empty">No legacy archive exceptions are registered.</p>
        <ul v-else><li v-for="item in trust.legacy" :key="`${item.purpose}:${item.archive_sha256}`"><div><strong>{{ item.purpose }}</strong><code>{{ item.archive_sha256 }}</code></div></li></ul>
      </section>
    </template>
  </section>
</template>

<style scoped>
.transport-trust-panel { margin-top:2rem; padding-top:1.5rem; border-top:.0625rem solid #ccd4cd; }
.trust-heading { display:flex; align-items:flex-start; justify-content:space-between; gap:1rem; }
.trust-forms { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:1rem; margin-top:1rem; }
.trust-box { display:grid; align-content:start; gap:.55rem; padding:1rem; border:.0625rem solid #c6d2c8; background:#fbfcfa; }
.trust-box h3, .trust-list h3 { margin:.1rem 0 .25rem; }
.trust-box label { font-weight:700; }
.trust-box input, .transport-trust-panel select { width:100%; min-height:2.9rem; padding:.65rem .75rem; border:.0625rem solid #829187; border-radius:.25rem; background:#fff; color:#18221c; font:inherit; }
.transport-trust-panel > label { display:block; margin:.75rem 0 .4rem; font-weight:700; }
.trust-list { margin-top:1.25rem; }
.trust-list ul { display:grid; gap:.5rem; margin:0; padding:0; list-style:none; }
.trust-list li { display:flex; align-items:center; justify-content:space-between; gap:1rem; min-width:0; padding:.75rem; border:.0625rem solid #d7dfd8; background:#fff; }
.trust-list li > div { min-width:0; overflow-wrap:anywhere; }
.trust-list code { margin-top:.3rem; }
.empty, .status-line { color:#526057; }
@media (max-width:48rem) { .trust-heading, .trust-list li { align-items:stretch; flex-direction:column; }.trust-forms { grid-template-columns:1fr; } }
</style>
