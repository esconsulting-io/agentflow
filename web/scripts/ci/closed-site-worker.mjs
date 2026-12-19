export default {
  fetch: () => new Response('This site is not available yet.\n', { status: 503, headers: { 'cache-control': 'no-store', 'x-robots-tag': 'noindex' } }),
};
