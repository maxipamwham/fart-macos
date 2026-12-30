# Inbox folder selection

Opening Inbox scans the default folder. Choose another folder or expand **Enter a folder path** for a one-time scan. **Use default Inbox** returns to the default. Rescanning clears selections. Scans read supported files directly in that folder, skip hidden files and subfolders, and leave the database unchanged.

Check the folder and active database before registering. Registration records paths, content fingerprints and metadata. It leaves originals where they are and creates no backup. Keep files at those paths and their drives connected for later access.

Only new files are selectable. The page counts already registered files and lists duplicates and changed files under **Held for review**. Filter by filename or type, then choose individual rows or set all visible rows to **Register only** or **Register + process**. Register only removes processing marks from those rows. Hidden selections still count and will be submitted. **Clear all selections** includes hidden rows.

Submit to register. The app rechecks selected files against the scan. For files marked for processing, follow the review button on the results page to choose models and start the batch. Registration alone never starts model processing.

## Held for review

Check the database name and full path in the banner before registering. If the database path changes after a scan, reopen Inbox and scan again.

When no new files are available, the review section opens automatically and the selection controls are hidden. **Show held file in Finder** locates the scanned file. For an identical file already registered, **View archive record** opens the existing entry in a separate tab. You can leave the extra copy in place. For duplicates within a scan, **Find in new files** locates the selectable copy without checking it.

If the contents at a registered path changed, compare the record with the current file. Preserve the changed version under a different name before restoring the original from a known copy. Rescan to refresh the list. Review actions never replace or remove files.

## Reconnect a missing original

If a drive is offline, reconnect it and refresh the archive item first. For a moved or renamed file, select **Locate missing original** on its Archive page or enter the full path. If Inbox finds identical content while the registered path is missing, **Verify this location** under Held for review opens the same review in a separate tab.

Check the active database, previous path and new path. **Update registered location** checks the file again and updates the existing record's filename and path. Cancel leaves the registration unchanged. Rescan the Inbox after reconnecting a file. Cards, analyses, notes, workspace links, review status and associated OCR copies remain attached. Historical text and previously exported indexes retain their original wording.

The file must match the recorded size and SHA-256 and retain its media type. Keep the original extension on text and word processing documents. Large files can take time to verify. A changed file, an already registered location, a restored original or unfinished work on the item prevents the update. Reconnection never moves, copies or overwrites a file.
