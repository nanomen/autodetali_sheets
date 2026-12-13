PRAGMA foreign_keys = ON;
CREATE TABLE metadata (key TEXT PRIMARY KEY, value_json TEXT NOT NULL);
CREATE TABLE sources (
  id TEXT PRIMARY KEY, title TEXT NOT NULL, url TEXT NOT NULL,
  publisher TEXT, document_date TEXT, locator TEXT,
  accessed_at TEXT NOT NULL, source_kind TEXT NOT NULL,
  notes TEXT, raw_json TEXT NOT NULL
);
CREATE TABLE entities (
  id TEXT PRIMARY KEY,
  type TEXT NOT NULL CHECK(type IN ('machine','engine','transmission','equipment')),
  category TEXT, brand TEXT NOT NULL, model TEXT NOT NULL,
  variant TEXT, market TEXT, notes TEXT, raw_json TEXT NOT NULL
);
CREATE INDEX ix_entities_model ON entities(brand, model);
CREATE INDEX ix_entities_category ON entities(type, category);
CREATE TABLE entity_sources (
  entity_id TEXT NOT NULL REFERENCES entities(id),
  source_id TEXT NOT NULL REFERENCES sources(id),
  PRIMARY KEY (entity_id,source_id)
);
CREATE TABLE specifications (
  id INTEGER PRIMARY KEY,
  entity_id TEXT NOT NULL REFERENCES entities(id),
  field_key TEXT NOT NULL,
  value_numeric REAL, value_text TEXT, value_json TEXT NOT NULL,
  unit TEXT, value_status TEXT NOT NULL,
  source_locator TEXT,
  UNIQUE(entity_id,field_key)
);
CREATE INDEX ix_spec_numeric ON specifications(field_key,value_numeric);
CREATE TABLE specification_sources (
  specification_id INTEGER NOT NULL REFERENCES specifications(id),
  source_id TEXT NOT NULL REFERENCES sources(id),
  PRIMARY KEY(specification_id,source_id)
);
CREATE TABLE relationships (
  id TEXT PRIMARY KEY,
  from_entity_id TEXT NOT NULL REFERENCES entities(id),
  to_entity_id TEXT NOT NULL REFERENCES entities(id),
  relationship_type TEXT NOT NULL, notes TEXT, raw_json TEXT NOT NULL
);
CREATE TABLE relationship_sources (
  relationship_id TEXT NOT NULL REFERENCES relationships(id),
  source_id TEXT NOT NULL REFERENCES sources(id),
  PRIMARY KEY(relationship_id,source_id)
);
CREATE TABLE operating_modes (
  id TEXT PRIMARY KEY,
  machine_id TEXT REFERENCES entities(id),
  equipment_id TEXT REFERENCES entities(id),
  name TEXT NOT NULL, mode_description TEXT,
  power_kw REAL, power_basis TEXT,
  power_value_type TEXT, power_kw_min REAL, power_kw_max REAL,
  engine_rpm REAL, equipment_rpm REAL,
  fuel_l_h_min REAL, fuel_l_h_max REAL,
  fuel_status TEXT NOT NULL, fuel_time_basis TEXT,
  fuel_measurement_type TEXT, fuel_scope TEXT,
  fuel_is_approximate INTEGER NOT NULL DEFAULT 0, fuel_quality_warning TEXT,
  fuel_relation TEXT, fuel_value_type TEXT, confidence TEXT,
  notes TEXT, raw_json TEXT NOT NULL,
  CHECK(fuel_l_h_min IS NULL OR fuel_l_h_min>=0),
  CHECK(fuel_l_h_max IS NULL OR fuel_l_h_max>=0),
  CHECK(fuel_l_h_min IS NULL OR fuel_l_h_max IS NULL OR fuel_l_h_min<=fuel_l_h_max)
);
CREATE TABLE operating_mode_sources (
  operating_mode_id TEXT NOT NULL REFERENCES operating_modes(id),
  source_id TEXT NOT NULL REFERENCES sources(id),
  PRIMARY KEY(operating_mode_id,source_id)
);
CREATE TABLE transmission_ratios (
  id INTEGER PRIMARY KEY,
  transmission_id TEXT NOT NULL REFERENCES entities(id),
  direction TEXT NOT NULL, gear_label TEXT NOT NULL,
  ratio REAL NOT NULL CHECK(ratio>0), source_id TEXT REFERENCES sources(id),
  UNIQUE(transmission_id,direction,gear_label)
);
CREATE TABLE curation_issues (
  id TEXT PRIMARY KEY, entity_id TEXT REFERENCES entities(id),
  issue_type TEXT NOT NULL, description TEXT NOT NULL, raw_json TEXT NOT NULL
);
CREATE TABLE crawl_targets (
  id INTEGER PRIMARY KEY, url TEXT NOT NULL, publisher TEXT,
  status TEXT NOT NULL, notes TEXT, raw_json TEXT NOT NULL
);
CREATE VIEW v_catalog AS
SELECT e.id,e.type,e.category,e.brand,e.model,e.variant,e.market,
 MAX(CASE WHEN s.field_key='engine_model' THEN s.value_text END) AS engine_model,
 MAX(CASE WHEN s.field_key='displacement_l' THEN s.value_numeric END) AS displacement_l,
 MAX(CASE WHEN s.field_key='power_kw' THEN s.value_numeric END) AS engine_power_kw,
 MAX(CASE WHEN s.field_key='power_kw' THEN s.value_numeric/0.73549875 END) AS engine_power_ps_derived,
 MAX(CASE WHEN s.field_key='rated_rpm' THEN s.value_numeric END) AS rated_rpm,
 MAX(CASE WHEN s.field_key='torque_nm' THEN s.value_numeric END) AS torque_nm,
 MAX(CASE WHEN s.field_key='torque_rpm' THEN s.value_numeric END) AS torque_rpm,
 MAX(CASE WHEN s.field_key='transmission_model' THEN s.value_text END) AS transmission_model,
 MAX(CASE WHEN s.field_key='transmission_type' THEN s.value_text END) AS transmission_type,
 MAX(CASE WHEN s.field_key='gears_forward' THEN s.value_numeric END) AS gears_forward,
 MAX(CASE WHEN s.field_key='gears_reverse' THEN s.value_numeric END) AS gears_reverse,
 MAX(CASE WHEN s.field_key='final_drive_ratio' THEN s.value_json END) AS final_drive_ratio,
 MAX(CASE WHEN s.field_key='power_consumed_kw' THEN s.value_numeric END) AS equipment_power_kw,
 MAX(CASE WHEN s.field_key='power_consumed_kw_max' THEN s.value_numeric END) AS equipment_power_kw_max,
 MAX(CASE WHEN s.field_key='power_consumed_relation' THEN s.value_text END) AS equipment_power_relation,
 e.notes
FROM entities e LEFT JOIN specifications s ON s.entity_id=e.id
GROUP BY e.id;
