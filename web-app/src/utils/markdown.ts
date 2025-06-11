import { marked } from 'marked';
import hljs from 'highlight.js';

// Configure marked with highlight.js once globally
marked.use({
  gfm: true,
  breaks: true,
  renderer: {
    code(code, language) {
      const validLanguage = language && hljs.getLanguage(language);
      const highlightedCode = validLanguage
        ? hljs.highlight(code, { language, ignoreIllegals: true }).value
        : hljs.highlightAuto(code).value;
      return `<pre class="bg-gray-100 p-3 rounded text-sm"><code>${highlightedCode}</code></pre>`;
    }
  }
});

/**
 * Unified markdown content renderer
 * Replaces 8 duplicate implementations across components
 */
export const getMarkedContent = (content: string): string => {
  if (!content || typeof content !== 'string') return '';
  
  try {
    return marked(content) as string;
  } catch (e) {
    console.error('[Markdown] Error rendering content:', e);
    return `<p class="text-red-500">Error rendering content.</p>`;
  }
};

/**
 * Pretty print utility for JSON data
 */
export const prettyPrintJson = (data: any): string => {
  if (typeof data === 'string') {
    try {
      return JSON.stringify(JSON.parse(data), null, 2);
    } catch (e) {
      return data;
    }
  }
  return JSON.stringify(data, null, 2);
}; 