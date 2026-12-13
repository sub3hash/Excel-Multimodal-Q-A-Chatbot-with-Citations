-- Optional, for large tenants: ANN vector indexes so VECTOR_SEARCH stops scanning every embedding.
-- BigQuery builds an index only once the table has enough rows; until then it falls back to brute force.
-- tenant_id is stored in the index so the tenant filter is applied before the search (pre-filtering).
CREATE VECTOR INDEX IF NOT EXISTS chunks_embedding_idx
ON `PROJECT.excelrag_core.chunks`(embedding)
STORING (tenant_id, doc_id, file_name, sheet, cell_range, text)
OPTIONS (index_type = 'IVF', distance_type = 'COSINE');

CREATE VECTOR INDEX IF NOT EXISTS images_embedding_idx
ON `PROJECT.excelrag_core.images`(embedding)
STORING (tenant_id, doc_id, file_name, sheet, cell, gcs_uri, caption, ocr_text, row_context, mime_type, image_id)
OPTIONS (index_type = 'IVF', distance_type = 'COSINE');
