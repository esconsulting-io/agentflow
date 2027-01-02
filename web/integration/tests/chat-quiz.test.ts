import { registerStructuredContentRenderer, type StructuredContentRendererElement } from "@es-agentflow/acorn-ui-elements";
import { visualArtifactBlocks } from "../src/lib/chat-visual-artifact.js";
import { expect, test } from 'vitest';
import { projectChatArtifact } from '../src/lib/live-chat-workspace-view.js';

test('quiz uses a list placeholder until the local questions are ready', () => {
  const ref = { id: 'quiz', type: 'quiz', title: 'Mission', state: 'ready' as const };
  expect(projectChatArtifact({ ref, status: 'loading', value: null })).toMatchObject({
    status: 'loading', loadingShape: 'list',
  });
  const content = { title: 'Mission', questions: [{ question: 'Crew size?', options: ['Three', 'Four'], correct: 1 }] };
  const value = { ...ref, generating: false, content };
  expect(projectChatArtifact({ ref, status: 'ready', value })).toMatchObject({ status: 'ready', body: { kind: 'prepared' } });
});

test('a mixed quiz checks sets, preserves false keys and compares free text without grading it', () => {
  registerStructuredContentRenderer();
  const reader = document.createElement('acorn-structured-content-renderer') as StructuredContentRendererElement;
  const questions = [
    { type: 'multiple_select', question: 'Which are planets?', options: ['Venus', 'Sun', 'Mars'], correct: [2, 0] },
    { type: 'true_false', question: 'The Sun is a planet.', correct: false },
    { type: 'short_answer', question: 'Describe the Sun.', correct: 'A star.' },
  ];
  reader.blocks = visualArtifactBlocks({ id: 'quiz', type: 'quiz', title: 'Space', generating: false, content: { questions } })!;
  document.body.append(reader);
  try {
    const press = (name: string) => [...reader.querySelectorAll('button')].find(button => button.textContent === name)!.click();
    press('Venus');
    press('Mars');
    press('Check answer');
    expect(reader.querySelector('[data-acorn-quiz-review]')!.textContent).toBe('Correct.');
    press('Next');
    reader.querySelector<HTMLButtonElement>('[aria-label="B. False"]')!.click();
    expect(reader.querySelector('[data-state=correct]')!.textContent).toContain('False');
    press('Next');
    const field = reader.querySelector('input')!;
    field.value = '   ';
    field.dispatchEvent(new Event('input'));
    press('Compare answer');
    expect(field.disabled).toBe(false);
    field.value = 'Our closest star';
    field.dispatchEvent(new Event('input'));
    press('Compare answer');
    expect(reader.textContent!.match(/Example answer: A star\./g)).toHaveLength(1);
    expect(reader.textContent).not.toContain('Incorrect');
  } finally {
    reader.remove();
  }
});
