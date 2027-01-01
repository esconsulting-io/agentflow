<script setup lang="ts">
import type { AgentLabSeedRequest } from '@es-agentflow/sdk';
import type { Component } from 'vue';
import type { ChatArtifactRenderers } from '../../lib/vue-artifact-renderers.js';
import { createApp, getCurrentInstance, onBeforeUnmount, onMounted, ref, shallowRef, useId, watch } from 'vue';
import { mountLiveChat, type ChatUI, type ChatOptions, type LiveController, type LeaveGuard } from './live-controller.js';
import type { ChatWorkspaceWelcome, SplitLayoutElement } from '@es-agentflow/acorn-ui-elements';
import type { ChatRepository, ChatSessionContext } from '../../lib/live-chat.js';
import {
  AcornBox, AcornButton, AcornConfirmationDialog, AcornFormField, AcornHeading, AcornInlineAlert, AcornInput, AcornText, AcornToast,
} from '@es-agentflow/acorn-ui-vue';
import type { ChatQuestionSetContext } from '../../lib/chat-question-set.js';
import CreateDialog from '../CreateDialog.vue';
import DiscardChangesDialog from '../DiscardChangesDialog.vue';
import ChatGoalDialog from './ChatGoalDialog.vue';
import FileDropDialog from '../FileDropDialog.vue';
import { createVueArtifactRendererBridge } from '../../lib/vue-artifact-renderers.js';
import './chat.css';
import './chat-csv-artifact-preview.css';
import './sent-attachments.css';

const props = defineProps<{
  hideHeader?: boolean;
  repository: ChatRepository; conversationId?: string; showConversationInfo?: boolean; artifactSplit?: SplitLayoutElement;
  wikiHref?: (path: string) => string;
  openAgentLab?: (seed: AgentLabSeedRequest) => void;
  questionSets?: ChatQuestionSetContext;
  questionSetRenderer?: Component;
  artifactRenderers?: ChatArtifactRenderers;
  workspaceConversationId?: string | null;
  focused?: boolean;
  inbox?: boolean;
  sessionContext?: ChatSessionContext;
  defaultAgentId?: string;
  welcome?: ChatWorkspaceWelcome;
}>();

const emit = defineEmits<{ ready: []; 'conversation-change': [id: string | null] }>();
const root = ref<HTMLElement>();
const renameInput = ref<HTMLInputElement | null>(null);
const ui = shallowRef<ChatUI>();
const id = useId();
const appContext = getCurrentInstance()?.appContext;
let controller: LiveController | undefined;

function options(): ChatOptions {
  const { questionSetRenderer, ...options } = props;
  return {
    ...options,
    mountQuestionSet: questionSetRenderer && ((element, panelProps) => {
      const app = createApp(questionSetRenderer, { ...panelProps });
      app.config.idPrefix = id + '-questions';
      const panel = app.mount(element) as unknown as LeaveGuard;
      return {
        get requiresLeaveGuard() { return panel.requiresLeaveGuard; },
        requestLeave: proceed => panel.requestLeave(proceed),
        dispose: () => app.unmount(),
      };
    }),
  };
}

function changed() { ui.value = controller?.snapshotUI(); }
onMounted(() => {
  controller = mountLiveChat(root.value!, options(), {
    id, changed, ready: () => emit('ready'),
    conversationChange: id => emit('conversation-change', id),
    artifactRenderers: createVueArtifactRendererBridge(() => props.artifactRenderers, appContext),
  });
  changed();
});
watch(options, next => controller?.update(next));
watch(renameInput, input => ui.value?.setRenameInput(input));
onBeforeUnmount(() => controller?.dispose());
defineExpose({
  focus: () => controller?.focus(),
  get requiresLeaveGuard() { void ui.value; return controller?.requiresLeaveGuard ?? false; },
  get contextBlocked() { void ui.value; return controller?.contextBlocked ?? false; },
  requestWorkspaceLeave(proceed: () => void) { if (controller) controller.requestLeave(proceed); else proceed(); },
});
</script>

<template>
  <Teleport v-if="ui?.actions && !hideHeader && $slots.actions" :to="ui.actions">
    <slot name="actions" />
  </Teleport>
  <Teleport v-if="ui?.welcomeFooter && $slots['welcome-footer']" :to="ui.welcomeFooter">
    <slot name="welcome-footer" />
  </Teleport>
  <div ref="root" tabindex="-1" class="chat-content acorn-chat-conversation" :data-sending-attachments="ui?.attachmentsSending ? '' : undefined"
    @pointerover="controller?.revealResponseActions($event.target)" @pointerout="controller?.revealResponseActions($event.relatedTarget)" />
  <template v-if="ui">
    <AcornToast v-if="ui.queueFeedback" class="chat-queue-toast" open floating :duration="0">
      {{ ui.queueFeedback.message }}
    </AcornToast>
    <AcornToast v-if="ui.conversationActionToast" class="chat-action-toast" open floating :duration="0">
      {{ ui.conversationActionToast }}
    </AcornToast>
    <CreateDialog :open="ui.renameOpen" title="Rename conversation" close-aria-label="Close rename dialog" :form-id="ui.renameFormId" submit-label="Save"
      :busy="ui.renameBusy" :submit-disabled="!ui.renameTitle.trim()" :initial-focus="renameInput"
      :return-focus="ui.conversationActionReturn ?? null" @close="ui.requestRenameClose">
      <form :id="ui.renameFormId" @submit.prevent="ui.saveConversationTitle">
        <AcornInput>
          <AcornFormField label="Conversation name">
            <input ref="renameInput" :value="ui.renameTitle" @input="ui.rename(($event.target as HTMLInputElement).value)" required autocomplete="off" :disabled="ui.renameBusy" />
          </AcornFormField>
        </AcornInput>
        <AcornInlineAlert v-if="ui.renameError" tone="danger" announcement="assertive">
          <div data-acorn-inline-alert-message><p>{{ ui.renameError }}</p></div>
        </AcornInlineAlert>
      </form>
    </CreateDialog>
    <DiscardChangesDialog :open="ui.renameDiscardOpen" :return-focus="ui.renameDiscardOrigin" title="Discard name change?"
      message="The conversation will keep its current name." @decide="ui.decideRenameDiscard" />
    <AcornConfirmationDialog :open="ui.deleteConversationOpen" hide-header-close :final-focus-element="ui.conversationActionReturn"
      @confirmation-action="ui.confirmDeleteConversation($event.detail.action === 'confirm')">
      <section data-acorn-confirmation-dialog-content>
        <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Delete conversation?</h2></AcornHeading></header>
        <div data-acorn-confirmation-dialog-body>
          <AcornBox><AcornText><p data-acorn-confirmation-dialog-message>This permanently deletes the conversation and its messages. This action cannot be undone.</p></AcornText></AcornBox>
        </div>
        <footer>
          <AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Cancel</button></AcornButton>
          <AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Delete conversation</button></AcornButton>
        </footer>
      </section>
    </AcornConfirmationDialog>
    <ChatGoalDialog v-if="repository.goal" :open="ui.goalOpen && Boolean(ui.visibleGoal)" :load="repository.goal"
      :conversation-id="ui.visibleGoal?.conversation.id" :return-focus="ui.visibleGoal?.trigger ?? null" @close="ui.closeGoal()" />
    <AcornText role="status"><p class="sr-only">{{ ui.clipboardStatus }}</p></AcornText>
    <AcornConfirmationDialog
      :open="Boolean(ui.messageConfirmation)"
      hide-header-close
      :final-focus-element="ui.messageActionOpener"
      @confirmation-action="ui.confirmMessageAction($event.detail.action === 'confirm')"
    >
      <section data-acorn-confirmation-dialog-content>
        <header>
          <AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>{{ ui.messageConfirmationCopy.title }}</h2></AcornHeading>
        </header>
        <div data-acorn-confirmation-dialog-body>
          <AcornBox><AcornText><p data-acorn-confirmation-dialog-message>{{ ui.messageConfirmationCopy.message }}</p></AcornText></AcornBox>
        </div>
        <footer>
          <AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Cancel</button></AcornButton>
          <AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>{{ ui.messageConfirmationCopy.confirm }}</button></AcornButton>
        </footer>
      </section>
    </AcornConfirmationDialog>
    <FileDropDialog :open="ui.attachmentUploadOpen" title="Attach files" description="Drop files here. Attachments are sent with your message." :return-focus="ui.attachmentReturn" @close="ui.closeUpload()" @select="ui.attachFiles" />
    <AcornConfirmationDialog :open="ui.leaveOpen" hide-header-close @confirmation-action="$event.detail.action === 'confirm' ? ui.discardChanges() : ui.keepEditing()">
      <section data-acorn-confirmation-dialog-content>
        <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Leave Chat?</h2></AcornHeading></header>
        <div data-acorn-confirmation-dialog-body>
          <AcornBox><AcornText><p data-acorn-confirmation-dialog-message>Your unsent drafts and attachments will be discarded.</p></AcornText></AcornBox>
        </div>
        <footer>
          <AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Keep chatting</button></AcornButton>
          <AcornButton variant="primary" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Discard drafts and leave</button></AcornButton>
        </footer>
      </section>
    </AcornConfirmationDialog>
  </template>
</template>
