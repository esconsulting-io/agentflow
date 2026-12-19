/** A repository operation that exists in the contract but has no implementation in this mode yet. */
export class AgentOperationUnavailableError extends Error {
  readonly operation: string;
  constructor(operation: string, reason: string) {
    super(`${operation} is unavailable: ${reason}`);
    this.name = "AgentOperationUnavailableError";
    this.operation = operation;
  }
}
/** Body for a typed stub that a scene session replaces in its own domain module. */
export function notImplemented(operation: string, scene: string): never {
  throw new AgentOperationUnavailableError(operation, `not implemented yet (owner: ${scene}).`);
}

type OperationKeys<T> = { [K in keyof T]: T[K] extends (...args: never[]) => unknown ? K : never }[keyof T] & string;
/**
 * The names of a domain's repository operations, checked at compile time to be complete:
 *   export const deleteOperations = operations<DeleteRepository>()(["deleteAgent"]);
 * Add the name here when you add an operation to your interface. Preview mode uses these lists to
 * reject operations it does not implement.
 */
export const operations = <T>() => <const L extends readonly OperationKeys<T>[]>(list: L & ([Exclude<OperationKeys<T>, L[number]>] extends [never] ? unknown : { missingOperation: Exclude<OperationKeys<T>, L[number]> })): readonly string[] => list;
