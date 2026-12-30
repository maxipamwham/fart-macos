# PDF analysis and editable results

The PDF item page has one Analyze PDF action. For an item without a card or earlier PDF result it starts first processing. If an existing card, OCR card, or previous PDF result exists, it starts a separate analysis and leaves the working card and item review status unchanged. New results appear under Saved analyses. Any active job for that item is reported rather than starting another.

All available saved analysis outputs, including original AI PDF cards and audio/video transcripts, have an Edit analysis action and Download TXT. An edit is stored as a separate working copy, and the original model response remains available for viewing. Download TXT exports the edited copy when one exists, otherwise the original. The main working card also has a separate Download card TXT action. Editing a saved analysis does not change the main working card or the item's review status.

Archive and Recently Added search both original and edited analysis text, including PDF card corrections. A match may come from a previous analysis or its original wording. Open Saved analyses to compare copies. See [Custom extraction](reanalysis_and_model_selection.md#custom-extraction) for how to use corrected transcripts and frame descriptions.

Edit conflicts are detected before saving. A submitted analysis can be up to 10 MB in UTF-8. The current schema includes separate tables for saved analysis edits. Back up an existing database before any upgrade. Original files and original model outputs are preserved.

Tests use disposable databases and mocked models; check results on the Mac. See [model selection](reanalysis_and_model_selection.md) and [progress and recovery](processing_pause.md).
