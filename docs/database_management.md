# Settings and archive databases

On first launch, enter an archive name separately from its folder. Check **Proposed database path**, choose **Review new archive**, verify the full path and select **Create and open archive**. The suggested folder is `~/AI Research Archive/Databases`. Review the Inbox path too. Confirmation creates the default folders and an empty database. Custom folders must already exist. It never replaces a file. You can also open an existing archive by path or with the macOS file chooser.

**Settings** shows the active path, database size, file creation date, schema information and counts. The creation date refers to the file on this drive. An older archive without a recorded version is identified by checking the expected schema. The app checks database integrity and required tables before opening an archive.

- Open an archive to switch the whole local server. Finish queued or running jobs first. Refresh old tabs after switching. The server rejects submissions from an earlier session.
- Save a default Inbox for each database. A one-time folder selection on the Inbox page leaves this setting unchanged.
- The last ten database locations and per-database Inbox paths are stored in `~/Library/Application Support/FART/archives.json`. A normal launch uses the last active database. A launch with `FART_DATABASE` set explicitly uses that path and remembers it on success. If a drive or file is missing, reconnect it or choose the correct database in Settings.
- Select **Create backup** to save a timestamped, verified SQLite snapshot. The default destination is the Backups folder shown in Settings. To recover, copy the snapshot to a new working location and open that copy in Settings.

The database contains research records and file references. Back up original files, OCR documents, generated media and Workspace History folders separately. Opening a backup keeps its existing file references. Moving or renaming originals can break them.

## Text and Word documents

New archives support UTF-8 and BOM-marked UTF-16 plain text and Markdown, Word DOCX and DOC, OpenDocument ODT and rich text RTF. For an older archive, finish processing, open **Settings** and choose **Back up and enable documents**. The upgrade verifies a backup in the displayed folder before changing the file type constraint. Rescan the Inbox after upgrading.

Registration references the original file. Analyze individually or in a batch with the document model, or use Custom extraction on the item. Body text is extracted locally with Python’s ZIP and XML libraries for DOCX and ODT, the open-source striprtf package for RTF, and macOS textutil for older binary DOC files. The tested RTF dependency is installed with `python -m pip install striprtf==0.0.35`.

Images, layout, headers, footnotes and other embedded content may be omitted. Review results against the original. Scanned documents need OCR first. The reader limits input files and decompressed document XML to 64 MiB each and does not unlock protected files.

See the [installer and first-run plan](installer_and_setup.md) for proposed changes to setup and default locations.
