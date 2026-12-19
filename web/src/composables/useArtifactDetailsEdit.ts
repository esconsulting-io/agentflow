import { computed, onBeforeUnmount, ref, watch } from 'vue';
import {
  ArtifactDetailsConflict, artifactDetailsChanges, artifactDetailsFields, artifactDetailsMatch, canEditArtifactDetails,
} from '../lib/artifact-details';
import type { ArtifactDetailsEdit, ArtifactDetailsFields } from '../lib/artifact-details';
import { ArtifactWriteError } from '../lib/artifacts';
import type { ArtifactTypeRecord } from '../lib/artifacts';
import type { ArtifactsRepository } from '../lib/artifacts-repository';

interface Options {
  repository(): ArtifactsRepository;
  contextKey(): string;
  type(): ArtifactTypeRecord | null;
  canManage(): boolean;
  accept(type: ArtifactTypeRecord): void;
}

interface Draft {
  id: string;
  baseline: ArtifactDetailsFields;
  values: ArtifactDetailsFields;
  busy: boolean;
  unconfirmed: boolean;
  error: string;
}

export function useArtifactDetailsEdit(options: Options) {
  const draft = ref<Draft | null>(null);
  let request: AbortController | undefined;
  const allowed = computed(() => {
    const type = options.type();
    return Boolean(type && canEditArtifactDetails(type) && options.canManage() && options.repository().updateDetails);
  });
  const changes = computed(() => draft.value ? artifactDetailsChanges(draft.value.baseline, draft.value.values) : {});
  const dirty = computed(() => Object.keys(changes.value).length > 0 ||
    Boolean(draft.value && !draft.value.values.label.trim()));
  const locked = computed(() => Boolean(draft.value?.busy || draft.value?.unconfirmed));

  function clear() {
    if (!locked.value) draft.value = null;
  }

  function start() {
    const type = options.type();
    if (!type || !allowed.value || draft.value) return;
    const baseline = artifactDetailsFields(type);
    draft.value = { id: type.id, baseline, values: { ...baseline }, busy: false, unconfirmed: false, error: '' };
  }

  async function save() {
    const edit = draft.value;
    const repository = options.repository();
    const patch = changes.value;
    if (!edit || locked.value || !allowed.value || !Object.keys(patch).length ||
      !edit.values.label.trim() || !repository.updateDetails) return;
    const context = options.contextKey();
    const current = request = new AbortController();
    edit.busy = true;
    edit.error = '';
    try {
      const saved = await repository.updateDetails({ context, id: edit.id, baseline: edit.baseline, changes: patch }, current.signal);
      if (request !== current || draft.value !== edit) return;
      if (saved.id !== edit.id || !artifactDetailsMatch(artifactDetailsFields(saved), patch)) throw new ArtifactWriteError(false);
      options.accept(saved);
      draft.value = null;
    } catch (error) {
      if (request !== current || draft.value !== edit) return;
      const conflict = error instanceof ArtifactWriteError && error.cause instanceof ArtifactDetailsConflict;
      edit.unconfirmed = conflict || !(error instanceof ArtifactWriteError && error.definite);
      edit.error = conflict ? 'Artifact details changed. Check saved details before saving again.'
        : edit.unconfirmed ? 'Couldn’t confirm the save. Check saved details before saving again.'
          : 'Couldn’t save artifact details. Your changes are still here.';
    } finally {
      if (request === current) {
        request = undefined;
        edit.busy = false;
      }
    }
  }

  async function check() {
    const edit = draft.value;
    if (!edit || !edit.unconfirmed || edit.busy) return;
    const patch = changes.value;
    const current = request = new AbortController();
    edit.busy = true;
    try {
      const saved = await options.repository().retrieveType(options.contextKey(), edit.id, current.signal);
      if (request !== current || draft.value !== edit) return;
      if (saved.id !== edit.id) throw new Error('Artifact type identity changed.');
      const baseline = artifactDetailsFields(saved);
      options.accept(saved);
      if (artifactDetailsMatch(baseline, patch)) {
        draft.value = null;
      } else {
        edit.baseline = baseline;
        edit.values = { ...baseline, ...patch };
        edit.unconfirmed = false;
        edit.error = 'Your changes differ from the saved details. Review them before saving again.';
      }
    } catch {
      if (request === current && draft.value === edit) edit.error = 'Couldn’t check saved artifact details. Try again.';
    } finally {
      if (request === current) {
        request = undefined;
        edit.busy = false;
      }
    }
  }

  function reset() {
    request?.abort();
    request = undefined;
    draft.value = null;
  }

  watch([options.repository, options.contextKey, () => options.type()?.id], reset, { flush: 'sync' });
  onBeforeUnmount(reset);

  const view = computed<ArtifactDetailsEdit | null>(() => {
    const edit = draft.value;
    if (!edit) return null;
    return {
      draft: edit.values, dirty: dirty.value, busy: edit.busy, unconfirmed: edit.unconfirmed, error: edit.error,
      canSave: allowed.value && !locked.value && Boolean(edit.values.label.trim()) && Object.keys(changes.value).length > 0,
      change(key, value) {
        if (draft.value !== edit || locked.value || !allowed.value) return;
        edit.values[key] = value;
        edit.error = '';
      },
      clear,
      save() { void save(); },
      check() { void check(); },
    };
  });

  return { allowed, dirty, locked, view, start, clear };
}
