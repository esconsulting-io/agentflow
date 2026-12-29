export function readResponseError(message: string, response: Response) {
  return Object.assign(new Error(message), { status: response.status, response });
}
