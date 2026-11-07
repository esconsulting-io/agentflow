# YouTube video

Create this inline artifact only when it is assigned to your agent. Emit one complete typed JSON object inside `<youtube_video>...</youtube_video>`, or use `create_artifact(artifact_type="youtube_video", content={...})`. Do not emit partial JSON or a raw HTML/Markdown substitute.

```xml
<youtube_video>{"videoId": "dQw4w9WgXcQ"}</youtube_video>
```

Preserve supplied facts, units, labels and dates. Do not invent missing values, causal explanations, answers, coordinates or targets. Only the fields listed below are accepted. Rendering does not perform provider lookups.

## Complete authoring contract

Required `videoId`: exactly 11 characters from ASCII letters, digits, underscore and hyphen; supply the actual YouTube video ID, not a URL or search query. Optional string `title`, string `channel`, and HTTPS `thumbnail` URL with a hostname and no username/password. No metadata lookup, video search, new provider call or autoplay is implied. Playback state stays local to the viewer.

## JSON body quoting

Inside the XML wrapper, emit a JSON object body and JSON-escape literal angle brackets in string values as `\u003c` and `\u003e`; an embedded closing tag must not terminate the outer artifact. These escapes decode back to the exact original text. Do not HTML-entity-escape a JSON body: `&lt;` would remain those literal characters. HTML entity escaping belongs only to XML attributes. With `create_artifact`/`update_artifact` JSON objects, pass natural strings; there is no XML wrapper to escape.
