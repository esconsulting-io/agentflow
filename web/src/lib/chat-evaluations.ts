import type { ChatQuestionSetContext } from './chat-question-set.ts';
import type { CatalogPage, EvaluationsRepository } from './evaluations/contracts.ts';

function pagesByOffset<T>(read: (cursor: string | null, signal: AbortSignal) => Promise<CatalogPage<T>>) {
  const cursors = new Map<number, string | null>([[0, null]]);
  return async (offset: number, signal: AbortSignal) => {
    const cursor = cursors.get(offset);
    if (cursor === undefined) throw new Error('Read the earlier pages first.');
    const { rows, next } = await read(cursor, signal);
    if (next !== null) cursors.set(offset + rows.length, next);
    return { rows, hasMore: next !== null };
  };
}

export function chatEvaluationsRepository(repository: EvaluationsRepository): ChatQuestionSetContext['repository'] {
  return { ...repository, runs: pagesByOffset(repository.runs), sets: pagesByOffset(repository.sets) };
}
