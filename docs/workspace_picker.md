# Add an item to workspaces

On an archive item's detail page, choose **Add this file to workspace**. A dialog lists active workspaces; those already associated are marked and cannot be selected again. Select one or more new workspaces, then choose Add to selected. Cancel or Escape closes the dialog without changing associations. Closed workspaces are not offered.

All selected workspaces are checked again on submission. If an item or a selected workspace no longer exists or a workspace has closed, no association from that request is added. Existing associations remain unchanged. Archive filters and the recent-items view are preserved after adding.

## Add checked files to one workspace

In Archive or Recently Added, check files in the list and choose the destination. The counted button appears under the list and in the details panel for multiple files or a single checked file different from the displayed one. Both selectors stay in sync. Check the count, then choose **Add 3 selected files to workspace** for a three-file selection. The results distinguish new and existing memberships. Follow the return link to the same filtered view. The separate **Add this file to workspace** button always acts on the displayed item.

Original files and cards remain unchanged.

## Manage a workspace

Open an active workspace and expand **Edit workspace details** to rename it or change its description. Clear the description and save to remove it. Reopen a closed workspace before changing its details or membership.

Use **Remove…** beside an item. Check the filename, path and workspace, then select **Remove from this workspace** or **Cancel**. The original PDF and its OCR copies count as one item. Removal preserves the archive record, files, cards, analyses, other memberships and workspace notes. Older notes stored on individual membership links become linked workspace notes. You can add the item again from Archive.

**Search notes** filters the current workspace. **Show all notes** resets the filter. Archive search also finds workspaces by name, description and note text, including closed workspaces. Choose the matching notes link to see those notes in context.

## Export a workspace as a ZIP

Open an active or closed workspace and select **Export workspace…**. Choose the content and destination. The default is an Exports folder beside the active database. **Verify and preview** checks the selected files against registered SHA-256 checksums and shows the destination, contents, estimated space and available space. Review any missing or changed files. You can reconnect them first, or explicitly create a ZIP without them. The README and optional index record omissions.

- Original files, workspace and file notes, a CSV index, working cards and saved text analyses are selected by default. OCR files are optional.
- Matching item numbers connect each original with its cards, transcripts, analyses and OCR copies. Original and edited analysis text are separate. Names are made portable and the CSV uses package paths.
- ZIPs are unencrypted. Review notes, prompts, file contents and metadata before sharing. The package is for reading and sharing research. Use Settings for a database backup.

Select **Create ZIP** and wait for **Workspace ZIP verified** before sharing it. **Show in Finder** selects the result. Existing ZIPs are preserved. The app checks for changed inputs again while writing and verifies the contents of the finished ZIP. Use **Cancel export** to stop. An interrupted server or disconnected drive can leave an incomplete ZIP. Start a new export if completion was never confirmed.

Only one export runs at a time. You can leave the page and use **View export status** on the workspace to return. The latest export status is held in memory until a new preview or server restart. Exporting leaves the workspace and original files in place.

## Delete a workspace and preserve its records

Open an active or closed workspace and choose **Delete workspace…** at the bottom. To keep the workspace available for reopening, use **Close workspace** instead.

**Preserve workspace notes and file index** starts checked. The confirmation shows the destination. By default the app creates a unique subfolder inside **Workspace History** beside the active database. Choose another location to save elsewhere. These are plain files containing research notes and full paths, so choose a private location.

- **Workspace Notes.txt** contains the title, description, workspace dates, notes, note dates and linked file references.
- **File Index.csv** lists associated files, original paths, SHA-256 fingerprints, types, dates added, roles and file notes.

The app checks both files before deleting the workspace. A failed export or a changed workspace stops deletion. Clearing the preservation checkbox requires a second confirmation and leaves no history entry.

After a preserved deletion, use **Show in Finder** on the confirmation or under **Workspaces → Workspace History**. The database records the saved folder location. Moving that folder breaks the shortcut. The files are a readable record, not an automatic restore feature. Deletion leaves original media, archive items, analyses, cards and other workspaces intact.
