# Object detail drawer prototype

Run from the repository root.

```sh
pnpm exec vite --config prototypes/object-detail-drawers/vite.config.ts
```

Open [Guardrails](http://127.0.0.1:5372/prototypes/object-detail-drawers/?view=single), [Skills](http://127.0.0.1:5372/prototypes/object-detail-drawers/?view=skill), or [Artifacts](http://127.0.0.1:5372/prototypes/object-detail-drawers/?view=artifact) and click **Edit details**.

Skill display uses the skill name as the drawer title and stacks the Description label above its value. Dividers separate Description, the information list, and Files. The skill editor and the other drawer examples use the existing Details list. Description shows up to three lines in display mode and scrolls inside a height-limited textarea in edit mode.

Skill files and artifact previews display beside Details on wide drawers and below them on narrow drawers. The preview slides away when editing starts so the form can use the drawer width. It returns after editing with the same selected skill file. Reduced motion uses a brief fade.

Save and Clear changes appear in a bar across the drawer. Clear changes restores the saved values and returns to display mode. Done editing exits a clean edit.

The examples use sample data. Drafts and saved changes are stored for the current page session.
