import { useEffect, useId, useState, type ReactNode } from 'react';
import {
  AcornBox, AcornButton, AcornConfirmationDialog, AcornDialog, AcornFileUpload, AcornFormField,
  AcornHeading, AcornInlineAlert, AcornInput, AcornLoadingIndicator, AcornStack, AcornText, AcornToast, TablerIcon,
} from '@es-agentflow/acorn-ui-react';
import type { ChatGoalDetails, ChatRepository } from '../../lib/live-chat.js';
import { readFailure, retryRead } from '../../lib/read-recovery.js';
import type { ChatUI } from './live-controller.js';

interface ConfirmProps {
  open: boolean;
  title: string;
  message: string;
  confirm: string;
  cancel?: string;
  returnFocus?: HTMLElement | null;
  primary?: boolean;
  decide(confirmed: boolean): void;
}

function Confirm({ open, title, message, confirm, cancel, returnFocus, primary, decide }: ConfirmProps) {
  return <AcornConfirmationDialog open={open} hideHeaderClose finalFocusElement={returnFocus ?? undefined}
    onConfirmationAction={event => decide(event.detail.action === 'confirm')}>
    <section data-acorn-confirmation-dialog-content="">
      <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title="">{title}</h2></AcornHeading></header>
      <div data-acorn-confirmation-dialog-body="">
        <AcornBox><AcornText><p data-acorn-confirmation-dialog-message="">{message}</p></AcornText></AcornBox>
      </div>
      <footer>
        <AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel="">{cancel ?? 'Cancel'}</button></AcornButton>
        <AcornButton variant={primary ? 'primary' : 'destructive'} size="sm"><button type="button" data-acorn-confirmation-dialog-confirm="">{confirm}</button></AcornButton>
      </footer>
    </section>
  </AcornConfirmationDialog>;
}

function Dialog({ open, title, closeLabel, close, initialFocus, returnFocus, busy, children, footer }: {
  open: boolean; title: string; closeLabel: string; close(): void; initialFocus?: HTMLElement | null;
  returnFocus?: HTMLElement | null; busy?: boolean; children: ReactNode; footer?: ReactNode;
}) {
  const [heading, setHeading] = useState<HTMLHeadingElement | null>(null);
  return <AcornDialog open={open} controlled initialFocusElement={initialFocus ?? heading} finalFocusElement={returnFocus ?? null}
    onDialogOpenChange={event => { if (!event.detail.open && !busy) close(); }}>
    <section data-acorn-dialog-content="">
      <header>
        <AcornHeading size="sm"><h2 ref={setHeading} tabIndex={-1} data-acorn-dialog-title="">{title}</h2></AcornHeading>
        <AcornButton variant="ghost" size="icon-sm">
          <button type="button" data-acorn-dialog-close="" disabled={busy} aria-label={closeLabel}>
            <TablerIcon name="x" data-acorn-button-icon="start" />
          </button>
        </AcornButton>
      </header>
      <div data-acorn-dialog-body=""><AcornBox>{children}</AcornBox></div>
      {footer && <footer>{footer}</footer>}
    </section>
  </AcornDialog>;
}

const labels: Record<string, string> = {
  in_progress: 'In progress', waiting: 'Waiting', blocked: 'Blocked', paused: 'Paused',
  completed: 'Completed', cancelled: 'Cancelled', pending: 'Pending', satisfied: 'Satisfied',
  failed: 'Failed', skipped: 'Skipped',
};

function Goal({ ui, load }: { ui: ChatUI; load: NonNullable<ChatRepository['goal']> }) {
  const id = ui.goalOpen && ui.visibleGoal?.conversation.id;
  const [attempt, retry] = useState(0);
  const [goal, setGoal] = useState<ChatGoalDetails>();
  const [error, setError] = useState<'denied' | 'error'>();
  useEffect(() => {
    setGoal(undefined);
    setError(undefined);
    if (!id) return;
    const request = new AbortController();
    retryRead(signal => load(id, signal), request.signal).then(value => {
      if (!request.signal.aborted) setGoal(value);
    }, reason => {
      const { status } = readFailure(reason);
      if (!request.signal.aborted) setError(status === 401 || status === 403 || status === 404 ? 'denied' : 'error');
    });
    return () => request.abort();
  }, [id, attempt, load]);
  return <Dialog open={!!id} title="Goal details" closeLabel="Close goal details" close={ui.closeGoal} returnFocus={ui.visibleGoal?.trigger}>
    {goal ? <AcornStack>
      <AcornHeading size="sm"><h3>{goal.objective}</h3></AcornHeading>
      {labels[goal.status] && <AcornText tone="secondary"><p>{labels[goal.status]}</p></AcornText>}
      {goal.summary && <AcornText><p>{goal.summary}</p></AcornText>}
      {!!goal.criteria.length && <AcornText><ul>{goal.criteria.map(item => <li key={item.id}>{item.title} · {labels[item.status]}</li>)}</ul></AcornText>}
    </AcornStack> : error ? <AcornInlineAlert tone="danger" announcement="assertive">
      <div data-acorn-inline-alert-message=""><p>{error === 'denied' ? 'Goal details are unavailable.' : 'Couldn’t load goal details.'}</p></div>
      {error === 'error' && <div data-acorn-inline-alert-actions="">
        <AcornButton variant="secondary" size="sm"><button type="button" onClick={() => retry(attempt + 1)}>Try again</button></AcornButton>
      </div>}
    </AcornInlineAlert> : <AcornStack direction="inline" role="status">
      <AcornLoadingIndicator variant="spinner" aria-hidden="true" /><AcornText size="sm"><span>Loading goal details…</span></AcornText>
    </AcornStack>}
  </Dialog>;
}

export function ChatDialogs({ ui, goal }: { ui: ChatUI; goal?: ChatRepository['goal'] }) {
  const inputId = useId();
  const [input, setInput] = useState<HTMLInputElement | null>(null);
  useEffect(() => { ui.setRenameInput(input); }, [ui, input]);
  return <>
    {ui.queueFeedback && <AcornToast className="chat-queue-toast" open floating duration={0}>{ui.queueFeedback.message}</AcornToast>}
    {ui.conversationActionToast && <AcornToast className="chat-action-toast" open floating duration={0}>{ui.conversationActionToast}</AcornToast>}
    <Dialog open={ui.renameOpen} title="Rename conversation" closeLabel="Close rename dialog" close={ui.requestRenameClose}
      initialFocus={input} returnFocus={ui.conversationActionReturn} busy={ui.renameBusy}
      footer={<AcornButton variant="primary" size="sm" loading={ui.renameBusy}>
        <button type="submit" form={ui.renameFormId} disabled={ui.renameBusy || !ui.renameTitle.trim()}>Save</button>
      </AcornButton>}>
      <form id={ui.renameFormId} onSubmit={event => { event.preventDefault(); void ui.saveConversationTitle(); }}>
        <AcornInput><AcornFormField label="Conversation name">
          <input ref={setInput} value={ui.renameTitle} onChange={event => ui.rename(event.target.value)}
            required autoComplete="off" disabled={ui.renameBusy} />
        </AcornFormField></AcornInput>
        {ui.renameError && <AcornInlineAlert tone="danger" announcement="assertive">
          <div data-acorn-inline-alert-message=""><p>{ui.renameError}</p></div>
        </AcornInlineAlert>}
      </form>
    </Dialog>
    <Confirm open={ui.renameDiscardOpen} title="Discard name change?" message="The conversation will keep its current name."
      cancel="Keep editing" confirm="Discard changes" returnFocus={ui.renameDiscardOrigin} decide={ui.decideRenameDiscard} />
    <Confirm open={ui.deleteConversationOpen} title="Delete conversation?" returnFocus={ui.conversationActionReturn}
      message="This permanently deletes the conversation and its messages. This action cannot be undone."
      confirm="Delete conversation" decide={ui.confirmDeleteConversation} />
    {goal && <Goal ui={ui} load={goal} />}
    <AcornText role="status"><p className="sr-only">{ui.clipboardStatus}</p></AcornText>
    <Confirm open={!!ui.messageConfirmation} {...ui.messageConfirmationCopy} returnFocus={ui.messageActionOpener} decide={ui.confirmMessageAction} />
    <Dialog open={ui.attachmentUploadOpen} title="Attach files" closeLabel="Close upload dialog" returnFocus={ui.attachmentReturn} close={ui.closeUpload}>
      <AcornFileUpload variant="area" label="Choose files" description="Drop files here. Attachments are sent with your message."
        onFileUploadSelectRequest={event => { if (event.detail.files.length) ui.attachFiles(event.detail.files); }}>
        <input id={inputId} type="file" data-acorn-file-upload-input="" aria-label="Choose files" multiple disabled={!ui.attachmentUploadOpen} />
      </AcornFileUpload>
    </Dialog>
    <Confirm open={ui.leaveOpen} title="Leave Chat?" message="Your unsent drafts and attachments will be discarded."
      cancel="Keep chatting" confirm="Discard drafts and leave" primary decide={discard => discard ? ui.discardChanges() : ui.keepEditing()} />
  </>;
}
