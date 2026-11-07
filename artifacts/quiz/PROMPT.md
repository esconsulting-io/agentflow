# Quiz

Create this inline artifact only when it is assigned to your agent. Emit one complete typed JSON object inside `<quiz>...</quiz>`, or use `create_artifact(artifact_type="quiz", content={...})`. Do not emit partial JSON or a raw HTML/Markdown substitute.

```xml
<quiz>{"questions": [{"question": "Which is larger?", "options": ["2", "3"], "correct": 1}]}</quiz>
```

Preserve supplied facts, units, labels and dates. Do not invent missing values, causal explanations, answers, coordinates or targets. Only the fields listed below are accepted. Rendering does not perform provider lookups.

## Complete authoring contract

Required `questions`: nonempty array of objects with required nonempty string `question`, `options` array of at least two nonempty strings, and integer `correct` as a zero-based index within options. Optional question string `explanation`; optional top-level string `title` and `description`. Answers are only the supplied correct indices; do not manufacture True/False choices for malformed input. Interactive choices are local viewer state, not persisted quiz submissions.

## JSON body quoting

Inside the XML wrapper, emit a JSON object body and JSON-escape literal angle brackets in string values as `\u003c` and `\u003e`; an embedded closing tag must not terminate the outer artifact. These escapes decode back to the exact original text. Do not HTML-entity-escape a JSON body: `&lt;` would remain those literal characters. HTML entity escaping belongs only to XML attributes. With `create_artifact`/`update_artifact` JSON objects, pass natural strings; there is no XML wrapper to escape.
