PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS cases (
    case_id TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    subforum TEXT,
    author_handle TEXT,
    primary_url TEXT NOT NULL,
    stitched_post_count INTEGER DEFAULT 1,
    cycle_date_approx TEXT,

    -- Patient Baseline
    age REAL,
    bmi REAL,
    amh_ng_ml REAL,
    afc_total INTEGER,
    afc_right INTEGER,
    afc_left INTEGER,
    baseline_e2_pg_ml REAL,
    baseline_fsh_iu_l REAL,
    baseline_lh_miu_ml REAL,
    diagnoses_json TEXT,
    genetic_testing_json TEXT,

    -- Protocol Summary
    cycle_number INTEGER,
    protocol_type TEXT NOT NULL,
    priming_type TEXT,
    priming_days INTEGER,
    starting_gonadotropin_iu REAL,
    dosing_pattern TEXT,
    total_stim_days INTEGER,
    antagonist_drug TEXT,
    antagonist_start_day INTEGER,
    adjuncts_json TEXT,
    trigger_day INTEGER,
    trigger_category TEXT,
    trigger_meds_json TEXT,
    trigger_hours_prior REAL,
    fertilization_method TEXT,

    -- Embryology Funnel Outcomes
    eggs_retrieved INTEGER,
    mature_mii INTEGER,
    maturity_rate_pct REAL,
    fertilized_2pn INTEGER,
    fertilization_rate_pct REAL,
    day3_embryos INTEGER,
    blastocysts_total INTEGER,
    blastocyst_rate_pct REAL,
    euploid_blasts INTEGER,
    pgt_m_unaffected_euploid INTEGER,
    live_births INTEGER,
    outcome_notes TEXT,

    -- Derived Analytics & Gate
    follicle_to_oocyte_index REAL,
    mii_to_retrieved_ratio REAL,
    peak_e2_pg_ml REAL,
    follicle_scan_checkpoints INTEGER NOT NULL,
    completeness_passed INTEGER NOT NULL,
    raw_record_json TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS daily_monitoring (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL REFERENCES cases(case_id) ON DELETE CASCADE,
    stim_day INTEGER NOT NULL,
    cycle_day INTEGER,
    e2_pg_ml REAL,
    p4_ng_ml REAL,
    lh_miu_ml REAL,
    fsh_iu_l REAL,
    endometrium_mm REAL,
    endometrium_pattern TEXT,
    measured_follicle_count INTEGER,
    follicles_ge_18mm INTEGER,
    follicles_ge_16mm INTEGER,
    follicles_ge_14mm INTEGER,
    right_follicles_json TEXT,
    left_follicles_json TEXT,
    combined_follicles_json TEXT,
    small_unmeasured_note TEXT,
    notes TEXT,
    UNIQUE(case_id, stim_day)
);

CREATE TABLE IF NOT EXISTS daily_medications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL REFERENCES cases(case_id) ON DELETE CASCADE,
    stim_day INTEGER NOT NULL,
    drug TEXT NOT NULL,
    dose REAL,
    unit TEXT,
    timing TEXT,
    dose_change_note TEXT
);

CREATE INDEX IF NOT EXISTS idx_cases_baseline ON cases(age, afc_total, amh_ng_ml);
CREATE INDEX IF NOT EXISTS idx_cases_protocol ON cases(protocol_type, priming_type, trigger_category);
CREATE INDEX IF NOT EXISTS idx_monitoring_case_day ON daily_monitoring(case_id, stim_day);
CREATE INDEX IF NOT EXISTS idx_meds_case_day ON daily_medications(case_id, stim_day);
