# Quiz

Create this inline artifact only when it is assigned to your agent. Emit one complete typed JSON object inside `<quiz>...</quiz>`. Do not emit partial JSON or a raw HTML/Markdown substitute.

<quiz>{"questions": [{"question": "Which is larger?", "options": ["2", "3"], "correct": 1}]}</quiz>

Preserve supplied facts, units, labels and dates. Do not invent missing values, causal explanations, answers, coordinates or targets. Only the fields listed below are accepted. Rendering does not perform provider lookups.

## Complete authoring contract

Supply a nonempty `questions` array. Each question has a nonblank `question`, an optional `explanation` shown after answering, and the answer key below. The quiz may include a `title` and `description`. Choose a format that fits the material. Use distinct, nonblank option strings and at least two options for choice, ordering and matching questions.

- `single_choice` (default when type is omitted) uses `options` and a zero-based integer `correct`.
- `true_false` uses a boolean `correct` without options.
- `multiple_select` uses `options` and a nonempty array of distinct zero-based correct indices in `correct`.
- `fill_blank` uses a question containing a blank and a short exact text answer in `correct`. Case and surrounding whitespace are ignored.
- `numeric` uses a finite number in `correct`. Give the units in the question.
- `short_answer` uses a sample answer in `correct` for self-review. Allow different phrasing.
- `ordering` uses shuffled `options` and the sequence of their indices in `correct`. Include every index exactly once.
- `matching` uses `options` for the left column and equally many distinct, shuffled `matches` for the right. Each entry in `correct` identifies the match index for the corresponding option. Use each index once.

Show one question at a time through the reader. Answers stay local. Omit scores, image questions and learner responses.

## JSON body quoting

Inside the XML wrapper, emit a JSON object body and JSON-escape literal angle brackets in string values as `\u003c` and `\u003e`; an embedded closing tag must not terminate the outer artifact. These escapes decode back to the exact original text. Do not HTML-entity-escape a JSON body: `&lt;` would remain those literal characters. HTML entity escaping belongs only to XML attributes. With `update_artifact` JSON objects, pass natural strings; there is no XML wrapper to escape.
