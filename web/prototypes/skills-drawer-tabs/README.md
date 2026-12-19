# Skills drawer prototype

Run from the repository root.

```sh
pnpm exec vite --config prototypes/skills-drawer-tabs/vite.config.ts
```

Open the [local preview](http://127.0.0.1:48765/). **Overview** shows the skill description and a stacked information list. Expand **SKILL.md** to read the full playbook.

**Files** fills the drawer below the tabs. A divider separates the scrollable file tree from the preview. Choose another file in the tree or use **Rendered** and **Source** to change how you read it. While editing, the text field fills the space below the filename and scrolls internally. On a narrow screen, the metadata follows the Overview card and the file tree sits above the preview.

Select **Edit skill** from either tab. Change the description in **Overview**. Under **Skill details**, type a tag and press Enter or select **Add tag** to add a chip. Use the × on a chip to remove it.

In **Files**, edit `SKILL.md` or a support file. Under **Add file**, choose **Upload files** to choose or drop UTF-8 text files, or **Create blank file** to start with an empty file at a relative path. Uploads use their original names at the root and reject path conflicts. Open the three-dot menu beside a support file in the tree, select **Remove file**, and confirm. **Save changes** applies edits from both tabs together. **Reset draft** restores the last saved values while keeping the editor open. Closing a drawer with edits asks whether to discard the draft.

This prototype uses sample data for `/configuration/skills`. Saves survive closing and reopening the drawer. Reloading the page resets the sample.
