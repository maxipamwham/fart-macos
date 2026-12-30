PRAGMA foreign_keys = ON;

CREATE TABLE schema_migrations (
  version INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  applied_utc TEXT NOT NULL
);

CREATE TABLE files (
  id INTEGER PRIMARY KEY,
  path TEXT NOT NULL UNIQUE,
  filename TEXT NOT NULL,
  media_type TEXT NOT NULL CHECK(media_type IN ('pdf','image','video','audio')),
  sha256 TEXT NOT NULL CHECK(length(sha256) = 64),
  size_bytes INTEGER NOT NULL CHECK(size_bytes >= 0),
  registered_utc TEXT NOT NULL,
  source_category TEXT NOT NULL DEFAULT 'unclassified',
  source_uri TEXT,
  source_notes TEXT,
  redaction_status TEXT NOT NULL DEFAULT 'uncertain',
  redaction_labels TEXT NOT NULL DEFAULT '[]',
  CHECK(json_valid(redaction_labels))
);
CREATE INDEX idx_files_media_type ON files(media_type);
CREATE INDEX idx_files_sha256 ON files(sha256);
CREATE INDEX idx_files_registered ON files(registered_utc);

-- Item status is separate from cards so unprocessed files can be reviewed.
CREATE TABLE archive_item_reviews (
  file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
  status TEXT NOT NULL CHECK(status IN ('preliminary','needs_further_review','reviewed')),
  updated_utc TEXT NOT NULL
);

CREATE TABLE cards (
  file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
  original_ai_card TEXT,
  editable_card TEXT,
  review_status TEXT NOT NULL DEFAULT 'preliminary'
    CHECK(review_status IN ('preliminary','needs_further_review','reviewed')),
  review_notes TEXT,
  generated_utc TEXT,
  edited_utc TEXT,
  model_id TEXT
);
CREATE INDEX idx_cards_review_status ON cards(review_status);

CREATE TABLE image_details (
  file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
  format TEXT,
  width INTEGER CHECK(width IS NULL OR width > 0),
  height INTEGER CHECK(height IS NULL OR height > 0),
  image_date TEXT,
  description TEXT,
  tags_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(tags_json)),
  notes TEXT,
  metadata_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(metadata_json))
);

CREATE TABLE video_details (
  file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
  duration_seconds REAL CHECK(duration_seconds IS NULL OR duration_seconds >= 0),
  width INTEGER CHECK(width IS NULL OR width > 0),
  height INTEGER CHECK(height IS NULL OR height > 0),
  video_codec TEXT,
  frame_rate TEXT,
  audio_codecs TEXT,
  video_date TEXT,
  description TEXT,
  tags_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(tags_json)),
  notes TEXT,
  metadata_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(metadata_json))
);

CREATE TABLE processing_runs (
  id INTEGER PRIMARY KEY,
  file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
  job_type TEXT NOT NULL,
  tool TEXT,
  model_id TEXT,
  status TEXT NOT NULL CHECK(status IN ('queued','running','completed','failed','interrupted','held')),
  started_utc TEXT,
  finished_utc TEXT,
  settings_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(settings_json)),
  output_path TEXT,
  error_text TEXT,
  notes TEXT
);
CREATE INDEX idx_processing_file ON processing_runs(file_id);
CREATE INDEX idx_processing_status ON processing_runs(status);

CREATE TABLE derivatives (
  id INTEGER PRIMARY KEY,
  source_file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE RESTRICT,
  derivative_file_id INTEGER NOT NULL UNIQUE REFERENCES files(id) ON DELETE RESTRICT,
  kind TEXT NOT NULL CHECK(kind IN ('ocr_pdf','enhanced_image','transcript','other')),
  tool TEXT,
  settings_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(settings_json)),
  created_utc TEXT NOT NULL,
  CHECK(source_file_id <> derivative_file_id),
  UNIQUE(source_file_id, derivative_file_id)
);
CREATE INDEX idx_derivatives_source ON derivatives(source_file_id);

-- A durable job record supports reconciliation after an interrupted OCR run.
CREATE TABLE ocr_jobs (
  id INTEGER PRIMARY KEY,
  source_file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE RESTRICT,
  source_sha256 TEXT NOT NULL CHECK(length(source_sha256) = 64),
  status TEXT NOT NULL CHECK(status IN ('pending','ocr_ready','indexed','failed','interrupted','held')),
  derivative_path TEXT,
  derivative_sha256 TEXT CHECK(derivative_sha256 IS NULL OR length(derivative_sha256) = 64),
  derivative_file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
  processing_run_id INTEGER REFERENCES processing_runs(id) ON DELETE SET NULL,
  created_utc TEXT NOT NULL,
  updated_utc TEXT NOT NULL,
  last_error TEXT,
  UNIQUE(source_file_id, source_sha256)
);
CREATE INDEX idx_ocr_jobs_status ON ocr_jobs(status);

CREATE TABLE analysis_outputs (
  id INTEGER PRIMARY KEY,
  file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
  processing_run_id INTEGER REFERENCES processing_runs(id) ON DELETE SET NULL,
  analysis_kind TEXT NOT NULL,
  output_path TEXT,
  output_sha256 TEXT CHECK(output_sha256 IS NULL OR length(output_sha256) = 64),
  model_id TEXT,
  prompt TEXT,
  response_text TEXT,
  created_utc TEXT NOT NULL
);
CREATE INDEX idx_analysis_file ON analysis_outputs(file_id);

-- Editable copies preserve each original analysis output.
CREATE TABLE analysis_output_edits (
  output_id INTEGER PRIMARY KEY REFERENCES analysis_outputs(id) ON DELETE CASCADE,
  source_file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
  edited_text TEXT NOT NULL,
  edited_utc TEXT NOT NULL
);
CREATE TABLE analysis_pdf_card_edits (
  source_file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
  card_file_id INTEGER NOT NULL REFERENCES cards(file_id) ON DELETE CASCADE,
  edited_text TEXT NOT NULL,
  edited_utc TEXT NOT NULL,
  PRIMARY KEY(source_file_id,card_file_id)
);

CREATE TABLE investigation_workspaces (
  id INTEGER PRIMARY KEY,
  title TEXT NOT NULL,
  description TEXT,
  status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','archived')),
  created_utc TEXT NOT NULL,
  updated_utc TEXT NOT NULL
);
CREATE TABLE workspace_files (
  workspace_id INTEGER NOT NULL REFERENCES investigation_workspaces(id) ON DELETE CASCADE,
  file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE RESTRICT,
  added_utc TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'reference',
  notes TEXT,
  PRIMARY KEY(workspace_id, file_id)
);
CREATE INDEX idx_workspace_files_file ON workspace_files(file_id);
CREATE TABLE workspace_notes (
  id INTEGER PRIMARY KEY,
  workspace_id INTEGER NOT NULL REFERENCES investigation_workspaces(id) ON DELETE CASCADE,
  file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
  note TEXT NOT NULL,
  created_utc TEXT NOT NULL,
  updated_utc TEXT NOT NULL
);
CREATE INDEX idx_workspace_notes_workspace ON workspace_notes(workspace_id);

-- Searchable cards: content and metadata can be rebuilt from canonical rows.
CREATE VIRTUAL TABLE card_search USING fts5(
  file_id UNINDEXED,
  filename,
  original_ai_card,
  editable_card,
  tokenize='unicode61'
);

CREATE TRIGGER trg_files_remove_search AFTER DELETE ON files BEGIN
  DELETE FROM card_search WHERE file_id = old.id;
END;
CREATE TRIGGER trg_cards_insert_search AFTER INSERT ON cards BEGIN
  INSERT INTO card_search(file_id, filename, original_ai_card, editable_card)
  SELECT new.file_id, filename, coalesce(new.original_ai_card,''), coalesce(new.editable_card,'')
  FROM files WHERE id = new.file_id;
END;
CREATE TRIGGER trg_cards_update_search AFTER UPDATE ON cards BEGIN
  DELETE FROM card_search WHERE file_id = new.file_id;
  INSERT INTO card_search(file_id, filename, original_ai_card, editable_card)
  SELECT new.file_id, filename, coalesce(new.original_ai_card,''), coalesce(new.editable_card,'')
  FROM files WHERE id = new.file_id;
END;
CREATE TRIGGER trg_cards_delete_search AFTER DELETE ON cards BEGIN
  DELETE FROM card_search WHERE file_id = old.file_id;
END;
CREATE TRIGGER trg_files_rename_search AFTER UPDATE OF filename ON files BEGIN
  UPDATE card_search SET filename = new.filename WHERE file_id = new.id;
END;

CREATE TABLE audio_details (
    file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
    duration_seconds REAL CHECK(duration_seconds IS NULL OR duration_seconds >= 0),
    audio_codec TEXT, sample_rate INTEGER, channels INTEGER,
    metadata_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(metadata_json))
);
