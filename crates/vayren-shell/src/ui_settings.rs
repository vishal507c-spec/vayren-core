//! Desktop UI settings for the VAYREN client (vayren-shell).
//!
//! Storage: `%USERPROFILE%\.vayren\ui_settings.json` (on other platforms the
//! home directory is used). Atomic write: the JSON is serialized to a sibling
//! temp file and `fs::rename`d over the target, so a crash mid-save can
//! never corrupt the previous settings file.

use std::collections::{BTreeMap, HashSet};
use std::fs;
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};

use crate::window_geometry::SavedWindow;

/// MARKET chart timeframes the desktop client persists and restores. Same
/// set the backend `available_timeframes` list offers; an unsupported saved
/// value falls back to the backend default (see [`UiSettings::load`]).
pub const SUPPORTED_MARKET_TIMEFRAMES: [&str; 7] = ["15m", "30m", "45m", "1h", "2h", "4h", "1D"];

/// Current MARKET chart settings schema. Older/missing versions migrate to
/// this; newer versions are preserved untouched and only known fields restore.
pub const MARKET_CHART_SCHEMA_VERSION: u32 = 2;

pub fn default_volume_indicator(order: i32) -> SavedIndicator {
    SavedIndicator {
        id: "volume".to_string(),
        name: "Vol".to_string(),
        visible: true,
        order,
        parameters: BTreeMap::from([
            ("bar_opacity".to_string(), 85.0),
            ("ma_length".to_string(), 0.0),
            ("pane_height".to_string(), 92.0),
        ]),
        extra: BTreeMap::new(),
    }
}

fn is_volume_key(id: &str, name: &str) -> bool {
    let raw = if id.is_empty() { name } else { id };
    matches!(raw.trim().to_ascii_lowercase().as_str(), "volume" | "vol")
}

fn default_true() -> bool {
    true
}

fn default_viewport_count() -> usize {
    200
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct SavedWatchlist {
    pub name: String,
    #[serde(default)]
    pub symbols: Vec<String>,
}

/// One persisted indicator/strategy attachment. Array order is the display
/// order; `order` is normalized from that array on every load/save so a
/// hand-edited file can never produce two different orders.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SavedIndicator {
    /// Canonical registry id (e.g. `obr_c1c4`). Empty only for legacy rows
    /// that predate ids; those are matched by display name on restore.
    #[serde(default)]
    pub id: String,
    #[serde(default)]
    pub name: String,
    #[serde(default = "default_true")]
    pub visible: bool,
    #[serde(default)]
    pub order: i32,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub parameters: BTreeMap<String, f64>,
    /// Preserve unknown future fields inside this row.
    #[serde(flatten, default, skip_serializing_if = "BTreeMap::is_empty")]
    pub extra: BTreeMap<String, serde_json::Value>,
}

impl Default for SavedIndicator {
    fn default() -> Self {
        Self {
            id: String::new(),
            name: String::new(),
            visible: true,
            order: 0,
            parameters: BTreeMap::new(),
            extra: BTreeMap::new(),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SavedViewport {
    #[serde(default)]
    pub first: f64,
    #[serde(default = "default_viewport_count")]
    pub count: usize,
    #[serde(default = "default_true")]
    pub follow_latest: bool,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub symbol: String,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub timeframe: String,
}

impl Default for SavedViewport {
    fn default() -> Self {
        Self {
            first: 0.0,
            count: default_viewport_count(),
            follow_latest: true,
            symbol: String::new(),
            timeframe: String::new(),
        }
    }
}

/// Versioned MARKET chart preferences. Lives inside the existing
/// `ui_settings.json`; never stores candles, broker state, orders or positions.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MarketChartSettings {
    #[serde(default)]
    pub schema_version: u32,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub indicators: Vec<SavedIndicator>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub scale_mode: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub panel_visible: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub viewport: Option<SavedViewport>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_screen: Option<String>,
    /// Preserve unknown future chart fields so a newer client's data survives.
    #[serde(flatten, default, skip_serializing_if = "BTreeMap::is_empty")]
    pub extra: BTreeMap<String, serde_json::Value>,
}

impl Default for MarketChartSettings {
    fn default() -> Self {
        Self {
            schema_version: MARKET_CHART_SCHEMA_VERSION,
            indicators: Vec::new(),
            scale_mode: None,
            panel_visible: None,
            viewport: None,
            last_screen: None,
            extra: BTreeMap::new(),
        }
    }
}

fn normalize_scale_mode(raw: &str) -> Option<String> {
    match raw.trim().to_ascii_lowercase().as_str() {
        "regular" | "price" | "₹" => Some("regular".to_string()),
        "percent" | "percentage" | "%" => Some("percent".to_string()),
        "log" | "logarithmic" => Some("log".to_string()),
        _ => None,
    }
}

fn normalize_screen(raw: &str) -> Option<String> {
    match raw.trim().to_ascii_lowercase().as_str() {
        "chart" | "market" => Some("chart".to_string()),
        "lab" => Some("lab".to_string()),
        "research" => Some("research".to_string()),
        "portfolio" => Some("portfolio".to_string()),
        "live" => Some("live".to_string()),
        "broker" => Some("broker".to_string()),
        "data" => Some("data".to_string()),
        _ => None,
    }
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct UiSettings {
    /// Saved MARKET chart timeframe (timeframe chip). `None` = never picked,
    /// backend default applies.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub chart_timeframe: Option<String>,
    /// Saved custom MARKET watchlists (never includes the virtual "All Symbols").
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub watchlists: Vec<SavedWatchlist>,
    /// Last active MARKET watchlist name ("All Symbols" or a custom list name).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub active_watchlist: Option<String>,
    /// Last selected MARKET chart symbol.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub selected_symbol: Option<String>,
    /// Pinned MARKET symbols (shown at top of watchlists).
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub pinned_symbols: Vec<String>,
    /// Versioned MARKET chart preferences (indicators, layout, viewport, tab).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub market_chart: Option<MarketChartSettings>,
    /// Last normal window bounds + maximize state. `None` = first launch
    /// (open maximized) or geometry that failed validation.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub window: Option<SavedWindow>,
    /// Preserve any unrecognized or legacy fields on disk so saving never strips user data.
    #[serde(flatten, default, skip_serializing_if = "BTreeMap::is_empty")]
    pub extra: BTreeMap<String, serde_json::Value>,
}

fn normalize_symbol(raw: &str) -> String {
    let mut text = raw.trim().to_ascii_uppercase();
    if let Some((_, rhs)) = text.rsplit_once(':') {
        text = rhs.trim().to_string();
    }
    if let Some(stripped) = text.strip_suffix("-EQ") {
        text = stripped.to_string();
    }
    text
}

fn is_all_symbols_alias(name: &str) -> bool {
    let trimmed = name.trim();
    trimmed.eq_ignore_ascii_case("All Symbols") || trimmed.eq_ignore_ascii_case("All Stocks")
}

fn dedupe_symbols(raw: Vec<String>) -> Vec<String> {
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    for s in raw {
        let sym = normalize_symbol(&s);
        if !sym.is_empty() && seen.insert(sym.clone()) {
            out.push(sym);
        }
    }
    out
}

impl UiSettings {
    /// Validate a timeframe against the supported set. Returns a normalized
    /// copy or `None` for unsupported values.
    pub fn validate_chart_timeframe(timeframe: &str) -> Option<String> {
        let tf = timeframe.trim();
        if tf.is_empty() {
            return None;
        }
        if SUPPORTED_MARKET_TIMEFRAMES.contains(&tf) {
            Some(tf.to_string())
        } else {
            None
        }
    }

    /// Normalize persisted watchlist/symbol/pin fields while preserving order and legacy data.
    pub fn normalize(&mut self) {
        self.chart_timeframe = self
            .chart_timeframe
            .as_deref()
            .and_then(Self::validate_chart_timeframe);

        let mut seen_lists = HashSet::new();
        let mut clean_lists = Vec::new();
        for wl in std::mem::take(&mut self.watchlists) {
            let name = wl.name.trim().to_string();
            if name.is_empty() || is_all_symbols_alias(&name) {
                continue;
            }
            if seen_lists.insert(name.to_ascii_lowercase()) {
                clean_lists.push(SavedWatchlist {
                    name,
                    symbols: dedupe_symbols(wl.symbols),
                });
            }
        }
        self.watchlists = clean_lists;

        self.active_watchlist = self.active_watchlist.as_deref().and_then(|raw| {
            let trimmed = raw.trim();
            if trimmed.is_empty() {
                None
            } else if is_all_symbols_alias(trimmed) {
                Some("All Symbols".to_string())
            } else {
                Some(trimmed.to_string())
            }
        });

        self.selected_symbol = self.selected_symbol.as_deref().and_then(|raw| {
            let sym = normalize_symbol(raw);
            if sym.is_empty() {
                None
            } else {
                Some(sym)
            }
        });

        // Preserve any legacy `pins` / `pinned` arrays into `pinned_symbols` as well.
        let mut pins = std::mem::take(&mut self.pinned_symbols);
        for key in ["pins", "pinned"] {
            if let Some(arr) = self.extra.get(key).and_then(|v| v.as_array()) {
                for item in arr {
                    if let Some(s) = item.as_str() {
                        pins.push(s.to_string());
                    }
                }
            }
        }
        self.pinned_symbols = dedupe_symbols(pins);
        self.window = self.window.take().and_then(SavedWindow::normalized);
        self.normalize_market_chart();
    }

    /// Normalize/validate the versioned chart section without ever downgrading
    /// a newer schema or dropping unknown future fields.
    pub fn normalize_market_chart(&mut self) {
        let Some(chart) = self.market_chart.as_mut() else {
            return;
        };
        let raw_version = chart.schema_version;
        if chart.schema_version < MARKET_CHART_SCHEMA_VERSION {
            chart.schema_version = MARKET_CHART_SCHEMA_VERSION;
        }

        let mut seen = HashSet::new();
        let mut clean = Vec::new();
        let mut has_volume = false;
        for mut row in std::mem::take(&mut chart.indicators) {
            row.id = row.id.trim().to_string();
            row.name = row.name.trim().to_string();
            if is_volume_key(&row.id, &row.name) {
                row.id = "volume".to_string();
                row.name = "Vol".to_string();
                has_volume = true;
            }
            let key = if row.id.is_empty() {
                row.name.to_ascii_lowercase()
            } else {
                row.id.to_ascii_lowercase()
            };
            if key.is_empty() || !seen.insert(key) {
                continue;
            }
            let mut params = BTreeMap::new();
            for (k, v) in std::mem::take(&mut row.parameters) {
                let key = k.trim().to_string();
                if !key.is_empty() && v.is_finite() {
                    params.insert(key, v);
                }
            }
            row.parameters = params;
            // Array order is the single source of truth for display order.
            row.order = clean.len() as i32;
            clean.push(row);
        }
        // Migrate every legacy chart (schema_version < 2): Volume was always
        // implicitly shown there, so a default attached Volume is seeded once
        // on upgrade. On schema_version >= 2 a missing Volume row means the
        // user explicitly removed it — never resurrect it on restart.
        let should_seed_volume = !has_volume && raw_version < MARKET_CHART_SCHEMA_VERSION;
        if should_seed_volume {
            clean.push(default_volume_indicator(clean.len() as i32));
        }
        chart.indicators = clean;

        chart.scale_mode = chart.scale_mode.as_deref().and_then(normalize_scale_mode);
        chart.last_screen = chart.last_screen.as_deref().and_then(normalize_screen);
        if let Some(vp) = chart.viewport.as_mut() {
            if !vp.first.is_finite() || vp.first < 0.0 {
                vp.first = 0.0;
            }
            vp.count = vp.count.clamp(10, 10_000);
        }
    }

    /// Load settings from `path`. Corrupt main files recover from `.bak`;
    /// when both fail the corrupt file is quarantined and the returned report
    /// carries the user-visible `RESTORE_ERROR` reason. A missing file is a
    /// normal first run (no error).
    pub fn load_with_report(path: &Path) -> (UiSettings, Option<String>) {
        if !path.exists() {
            let backup = backup_path(path);
            if let Ok(mut settings) = read_settings(&backup) {
                settings.normalize();
                return (settings, None);
            }
            return (UiSettings::default(), None);
        }
        match read_settings(path) {
            Ok(mut settings) => {
                settings.normalize();
                (settings, None)
            }
            Err(primary) => {
                let backup = backup_path(path);
                if let Ok(mut settings) = read_settings(&backup) {
                    settings.normalize();
                    let quarantine = quarantine_corrupt(path);
                    eprintln!(
                        "ui settings: recovered from {} (quarantined corrupt main as {})",
                        backup.display(),
                        quarantine.display()
                    );
                    return (settings, None);
                }
                let quarantine = quarantine_corrupt(path);
                let mut settings = UiSettings::default();
                settings.normalize();
                (
                    settings,
                    Some(format!(
                        "Settings unreadable ({primary}); corrupt file quarantined as {}",
                        quarantine.display()
                    )),
                )
            }
        }
    }

    /// Backward-compatible loader used by callers that do not surface the
    /// recovery report. New startup code should use [`load_with_report`].
    pub fn load(path: &Path) -> UiSettings {
        Self::load_with_report(path).0
    }

    /// Atomically write settings: rotate the last valid file to `.bak`, write
    /// `<target>.tmp`, fsync it, then rename over the target. The Windows
    /// remove-and-retry fallback stays, but `.bak` is the recovery copy if the
    /// rename window is interrupted.
    pub fn save_atomic(&self, path: &Path) -> io::Result<()> {
        let mut clean = self.clone();
        clean.normalize();
        let dir = path.parent().unwrap_or_else(|| Path::new("."));
        fs::create_dir_all(dir)?;
        // Never rotate a corrupt file over the last known-good backup.
        if path.exists() {
            if let Ok(text) = fs::read_to_string(path) {
                if serde_json::from_str::<UiSettings>(&text).is_ok() {
                    let _ = fs::copy(path, backup_path(path));
                }
            }
        }
        let body = serde_json::to_string_pretty(&clean).unwrap_or_else(|_| "{}".to_string());
        let tmp = dir.join(format!(
            "{}.tmp",
            path.file_name()
                .unwrap_or_else(|| path.as_os_str())
                .to_string_lossy()
        ));
        {
            let mut file = fs::File::create(&tmp)?;
            file.write_all(body.as_bytes())?;
            file.sync_all()?;
        }
        // Older-Windows `fs::rename` refuses when the target exists; remove
        // and retry so the save still lands (the `.bak` copy above survives a
        // failure between remove and rename).
        if fs::rename(&tmp, path).is_err() {
            let _ = fs::remove_file(path);
            fs::rename(&tmp, path)?;
        }
        Ok(())
    }
}

/// `<target>.bak` — the last known-good settings copy.
pub fn backup_path(path: &Path) -> PathBuf {
    let mut raw = path.as_os_str().to_os_string();
    raw.push(".bak");
    PathBuf::from(raw)
}

fn read_settings(path: &Path) -> Result<UiSettings, String> {
    let text = fs::read_to_string(path).map_err(|err| err.to_string())?;
    serde_json::from_str::<UiSettings>(&text).map_err(|err| err.to_string())
}

fn quarantine_corrupt(path: &Path) -> PathBuf {
    let stamp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let mut candidate = path.as_os_str().to_os_string();
    candidate.push(format!(".corrupt-{stamp}"));
    let mut out = PathBuf::from(candidate);
    let mut counter = 1u32;
    while out.exists() {
        let mut next = path.as_os_str().to_os_string();
        next.push(format!(".corrupt-{stamp}-{counter}"));
        out = PathBuf::from(next);
        counter += 1;
    }
    if fs::rename(path, &out).is_err() {
        // Quarantine is best-effort evidence preservation; never delete the
        // only copy just because the rename failed.
        eprintln!("ui settings: could not quarantine {}", path.display());
    }
    out
}

/// Debounced settings writer. The base copy is cached so repeated UI
/// mutations do not re-read the file; high-frequency viewport/layout writes
/// coalesce into one trailing save (~300 ms). Critical mutations call
/// [`SettingsWriter::flush`] (or `store_now`) for immediate durability.
#[derive(Clone)]
pub struct SettingsWriter {
    inner: std::rc::Rc<SettingsWriterInner>,
}

enum WriterJob {
    Save(PathBuf, UiSettings),
    Flush(std::sync::mpsc::Sender<()>),
}

struct SettingsWriterInner {
    path: PathBuf,
    base: std::cell::RefCell<Option<UiSettings>>,
    pending: std::cell::RefCell<Option<UiSettings>>,
    timer: slint::Timer,
    tx: std::sync::mpsc::Sender<WriterJob>,
}

impl SettingsWriter {
    pub fn new(path: PathBuf) -> Self {
        Self::with_base(path, None)
    }

    pub fn with_base(path: PathBuf, base: Option<UiSettings>) -> Self {
        let (tx, rx) = std::sync::mpsc::channel::<WriterJob>();
        let _ = std::thread::Builder::new()
            .name("vayren-ui-settings".to_string())
            .spawn(move || {
                while let Ok(job) = rx.recv() {
                    match job {
                        WriterJob::Save(mut target, mut settings) => {
                            let mut flush_acks = Vec::new();
                            while let Ok(next) = rx.try_recv() {
                                match next {
                                    WriterJob::Save(p, s) => {
                                        target = p;
                                        settings = s;
                                    }
                                    WriterJob::Flush(ack) => flush_acks.push(ack),
                                }
                            }
                            if let Err(err) = settings.save_atomic(&target) {
                                eprintln!("Failed to persist UI settings: {err}");
                            }
                            for ack in flush_acks {
                                let _ = ack.send(());
                            }
                        }
                        WriterJob::Flush(ack) => {
                            let _ = ack.send(());
                        }
                    }
                }
            });
        Self {
            inner: std::rc::Rc::new(SettingsWriterInner {
                path,
                base: std::cell::RefCell::new(base),
                pending: std::cell::RefCell::new(None),
                timer: slint::Timer::default(),
                tx,
            }),
        }
    }

    /// Cached settings snapshot (loaded once on first use).
    pub fn settings(&self) -> UiSettings {
        if let Some(base) = self.inner.base.borrow().as_ref() {
            return base.clone();
        }
        let loaded = UiSettings::load(&self.inner.path);
        *self.inner.base.borrow_mut() = Some(loaded.clone());
        loaded
    }

    /// Replace the cached base and schedule a trailing asynchronous save.
    pub fn store(&self, settings: UiSettings) {
        *self.inner.base.borrow_mut() = Some(settings.clone());
        *self.inner.pending.borrow_mut() = Some(settings);
        let pending = self.inner.pending.clone();
        let path = self.inner.path.clone();
        let tx = self.inner.tx.clone();
        self.inner.timer.start(
            slint::TimerMode::SingleShot,
            Duration::from_millis(300),
            move || {
                if let Some(settings) = pending.borrow_mut().take() {
                    let _ = tx.send(WriterJob::Save(path.clone(), settings));
                }
            },
        );
    }

    /// Enqueue immediate background write without blocking the Slint UI thread.
    pub fn store_async(&self, settings: UiSettings) {
        self.inner.timer.stop();
        *self.inner.base.borrow_mut() = Some(settings.clone());
        *self.inner.pending.borrow_mut() = None;
        let _ = self
            .inner
            .tx
            .send(WriterJob::Save(self.inner.path.clone(), settings));
    }

    /// Immediate durable synchronous save (tests and critical exit points).
    pub fn store_now(&self, settings: UiSettings) {
        self.inner.timer.stop();
        *self.inner.base.borrow_mut() = Some(settings.clone());
        *self.inner.pending.borrow_mut() = None;
        if let Err(err) = settings.save_atomic(&self.inner.path) {
            eprintln!("Failed to persist UI settings: {err}");
        }
    }

    /// Write any pending trailing save now (window close / shutdown).
    pub fn flush(&self) {
        self.inner.timer.stop();
        if let Some(settings) = self.inner.pending.borrow_mut().take() {
            let _ = self
                .inner
                .tx
                .send(WriterJob::Save(self.inner.path.clone(), settings));
        }
        let (ack_tx, ack_rx) = std::sync::mpsc::channel();
        if self.inner.tx.send(WriterJob::Flush(ack_tx)).is_ok() {
            let _ = ack_rx.recv_timeout(Duration::from_secs(2));
        }
    }

    pub fn path(&self) -> &Path {
        &self.inner.path
    }
}

/// The default settings path: `%USERPROFILE%\.vayren\ui_settings.json`
/// (overridable via `VAYREN_UI_SETTINGS`; isolated to temp under `cfg(test)`).
pub fn default_settings_path() -> PathBuf {
    if let Ok(raw) = std::env::var("VAYREN_UI_SETTINGS") {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed);
        }
    }
    #[cfg(test)]
    {
        return std::env::temp_dir().join(format!(
            "vayren-test-ui-settings-{}.json",
            std::process::id()
        ));
    }
    #[cfg(not(test))]
    {
        home_dir().join(".vayren").join("ui_settings.json")
    }
}

#[cfg(not(test))]
fn home_dir() -> PathBuf {
    std::env::var_os("USERPROFILE")
        .map(PathBuf::from)
        .or_else(|| std::env::var_os("HOME").map(PathBuf::from))
        .unwrap_or_else(|| PathBuf::from("."))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn test_path(name: &str) -> PathBuf {
        std::env::temp_dir().join(format!(
            "vayren-ui-settings-{name}-{}.json",
            std::process::id()
        ))
    }

    #[test]
    fn supported_timeframes_are_the_market_set() {
        assert_eq!(
            SUPPORTED_MARKET_TIMEFRAMES,
            ["15m", "30m", "45m", "1h", "2h", "4h", "1D"]
        );
    }

    #[test]
    fn load_returns_default_when_file_is_missing() {
        let path = test_path("missing");
        let _ = fs::remove_file(&path);
        assert_eq!(UiSettings::load(&path), UiSettings::default());
    }

    #[test]
    fn save_then_load_roundtrips_chart_timeframe() {
        let path = test_path("roundtrip");
        let _ = fs::remove_file(&path);
        let mut settings = UiSettings::default();
        settings.chart_timeframe = UiSettings::validate_chart_timeframe("1D");
        settings.save_atomic(&path).unwrap();
        assert_eq!(
            UiSettings::load(&path).chart_timeframe.as_deref(),
            Some("1D")
        );
        let _ = fs::remove_file(&path);
    }

    #[test]
    fn save_replaces_a_previous_value() {
        let path = test_path("replace");
        let _ = fs::remove_file(&path);
        let mut first = UiSettings::default();
        first.chart_timeframe = UiSettings::validate_chart_timeframe("45m");
        first.save_atomic(&path).unwrap();
        let mut second = UiSettings::default();
        second.chart_timeframe = UiSettings::validate_chart_timeframe("1D");
        second.save_atomic(&path).unwrap();
        assert_eq!(
            UiSettings::load(&path).chart_timeframe.as_deref(),
            Some("1D")
        );
        let _ = fs::remove_file(&path);
    }

    #[test]
    fn window_bounds_roundtrip_and_legacy_files_mean_first_launch() {
        let path = test_path("window-bounds");
        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(backup_path(&path));
        fs::write(&path, r#"{"chart_timeframe":"1D"}"#).unwrap();
        let legacy = UiSettings::load(&path);
        assert!(
            legacy.window.is_none(),
            "settings written before window persistence start maximized"
        );

        let mut settings = legacy;
        let bounds = SavedWindow {
            x: 100,
            y: 40,
            width: 1200,
            height: 760,
            maximized: true,
            scale_factor: 1.25,
        };
        settings.window = Some(bounds);
        settings.save_atomic(&path).unwrap();
        assert_eq!(UiSettings::load(&path).window, Some(bounds));
        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(backup_path(&path));
    }

    #[test]
    fn invalid_saved_window_bounds_are_dropped() {
        let path = test_path("window-invalid");
        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(backup_path(&path));
        fs::write(
            &path,
            r#"{"window":{"x":10,"y":10,"width":0,"height":700,"maximized":true,"scale_factor":1.0}}"#,
        )
        .unwrap();
        assert!(UiSettings::load(&path).window.is_none());
        fs::write(
            &path,
            r#"{"window":{"x":10,"y":10,"width":1100,"height":700,"scale_factor":0.0}}"#,
        )
        .unwrap();
        assert!(UiSettings::load(&path).window.is_none());
        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(backup_path(&path));
    }

    #[test]
    fn invalid_or_garbage_files_fall_back_to_default() {
        let path = test_path("invalid");
        let _ = fs::remove_file(&path);
        fs::write(&path, "{ not json").unwrap();
        assert_eq!(UiSettings::load(&path), UiSettings::default());
        fs::write(&path, r#"{"chart_timeframe": "5m"}"#).unwrap();
        assert_eq!(
            UiSettings::load(&path).chart_timeframe,
            None,
            "unsupported saved timeframe falls back"
        );
        let _ = fs::remove_file(&path);
    }

    #[test]
    fn save_survives_a_pre_existing_file() {
        let path = test_path("preexisting");
        let _ = fs::remove_file(&path);
        fs::write(&path, r#"{"chart_timeframe": "2h"}"#).unwrap();
        let mut settings = UiSettings::default();
        settings.chart_timeframe = UiSettings::validate_chart_timeframe("4h");
        settings.save_atomic(&path).unwrap();
        assert_eq!(
            UiSettings::load(&path).chart_timeframe.as_deref(),
            Some("4h")
        );
        let _ = fs::remove_file(&path);
    }

    fn chart_indicator(id: &str, name: &str, order: i32) -> SavedIndicator {
        SavedIndicator {
            id: id.to_string(),
            name: name.to_string(),
            visible: true,
            order,
            parameters: BTreeMap::from([("extendBars".to_string(), 7.0)]),
            extra: BTreeMap::new(),
        }
    }

    #[test]
    fn market_chart_roundtrips_versioned_preferences() {
        let path = test_path("market-chart");
        let _ = fs::remove_file(&path);
        let mut settings = UiSettings::default();
        settings.market_chart = Some(MarketChartSettings {
            schema_version: MARKET_CHART_SCHEMA_VERSION,
            indicators: vec![
                chart_indicator("obr_c1c4", "OBR", 0),
                chart_indicator("sma", "SMA", 1),
            ],
            scale_mode: Some("percent".to_string()),
            panel_visible: Some(false),
            viewport: Some(SavedViewport {
                first: 42.5,
                count: 180,
                follow_latest: false,
                ..Default::default()
            }),
            last_screen: Some("chart".to_string()),
            extra: BTreeMap::from([("future".to_string(), serde_json::json!({"x": 1}))]),
        });
        settings.save_atomic(&path).unwrap();
        let loaded = UiSettings::load(&path);
        let chart = loaded.market_chart.expect("chart section survives");
        assert_eq!(chart.schema_version, MARKET_CHART_SCHEMA_VERSION);
        assert_eq!(chart.indicators.len(), 2);
        assert_eq!(chart.indicators[0].id, "obr_c1c4");
        assert_eq!(chart.indicators[0].order, 0);
        assert_eq!(chart.indicators[1].order, 1);
        assert_eq!(chart.indicators[0].parameters.get("extendBars"), Some(&7.0));
        assert_eq!(chart.scale_mode.as_deref(), Some("percent"));
        assert_eq!(chart.panel_visible, Some(false));
        assert_eq!(chart.viewport.as_ref().map(|v| v.first), Some(42.5));
        assert_eq!(chart.last_screen.as_deref(), Some("chart"));
        assert_eq!(
            chart.extra.get("future"),
            Some(&serde_json::json!({"x": 1}))
        );
        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(backup_path(&path));
    }

    #[test]
    fn market_chart_migrates_legacy_rows_and_normalizes_order() {
        let path = test_path("market-chart-legacy");
        let _ = fs::remove_file(&path);
        fs::write(
            &path,
            r#"{
  "market_chart": {
    "indicators": [
      { "id": "OBR_C1C4", "name": "OBR", "visible": true, "order": 9 },
      { "id": "obr_c1c4", "name": "OBR dup", "visible": false, "order": 8 },
      { "name": "SMA", "visible": true, "parameters": { "period": 20 } }
    ],
    "scale_mode": "Logarithmic",
    "viewport": { "first": -4, "count": 1 }
  },
  "unknown_top": { "keep": true }
}"#,
        )
        .unwrap();
        let loaded = UiSettings::load(&path);
        let chart = loaded.market_chart.expect("legacy chart section migrates");
        assert_eq!(chart.schema_version, MARKET_CHART_SCHEMA_VERSION);
        assert_eq!(
            chart.indicators.len(),
            3,
            "duplicate canonical id dropped; legacy v0 seeds the once-implicit Volume"
        );
        assert_eq!(chart.indicators[0].id, "OBR_C1C4");
        assert_eq!(chart.indicators[0].order, 0);
        assert_eq!(chart.indicators[1].name, "SMA");
        assert_eq!(chart.indicators[1].order, 1);
        assert_eq!(chart.indicators[2].id, "volume");
        assert_eq!(chart.indicators[2].order, 2);
        assert_eq!(chart.scale_mode.as_deref(), Some("log"));
        assert_eq!(chart.viewport.as_ref().map(|v| v.first), Some(0.0));
        assert_eq!(chart.viewport.as_ref().map(|v| v.count), Some(10));
        assert_eq!(
            loaded.extra.get("unknown_top"),
            Some(&serde_json::json!({"keep": true}))
        );
        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(backup_path(&path));
    }

    #[test]
    fn market_chart_visibility_and_removal_persist_across_reopen() {
        let path = test_path("market-chart-visibility");
        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(backup_path(&path));

        // Hide one row, keep another visible with its parameters.
        let mut settings = UiSettings::default();
        let mut hidden = chart_indicator("obr_c1c4", "OBR", 0);
        hidden.visible = false;
        settings.market_chart = Some(MarketChartSettings {
            schema_version: MARKET_CHART_SCHEMA_VERSION,
            indicators: vec![hidden, chart_indicator("sma", "SMA", 1)],
            scale_mode: Some("regular".to_string()),
            panel_visible: Some(true),
            viewport: None,
            last_screen: None,
            extra: BTreeMap::new(),
        });
        settings.save_atomic(&path).unwrap();

        let reopened = UiSettings::load(&path);
        let chart = reopened
            .market_chart
            .as_ref()
            .expect("chart section survives");
        assert_eq!(chart.indicators.len(), 2);
        assert!(!chart.indicators[0].visible, "hidden rows stay hidden");
        assert!(chart.indicators[1].visible);
        assert_eq!(
            chart.indicators[1].parameters.get("extendBars"),
            Some(&7.0),
            "parameters ride the same row"
        );

        // Remove the hidden row and persist again (toolbar delete path).
        let mut trimmed = reopened;
        trimmed
            .market_chart
            .as_mut()
            .unwrap()
            .indicators
            .retain(|row| row.id != "obr_c1c4");
        trimmed.save_atomic(&path).unwrap();

        let after_remove = UiSettings::load(&path);
        let ids: Vec<_> = after_remove
            .market_chart
            .unwrap()
            .indicators
            .into_iter()
            .map(|row| row.id)
            .collect();
        assert_eq!(ids, vec!["sma".to_string()], "removal is durable");
        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(backup_path(&path));
    }

    #[test]
    fn market_chart_normalize_drops_non_finite_parameters() {
        let mut settings = UiSettings::default();
        settings.market_chart = Some(MarketChartSettings {
            schema_version: 0,
            indicators: vec![SavedIndicator {
                id: "obr_c1c4".to_string(),
                name: "OBR".to_string(),
                visible: true,
                order: 5,
                parameters: BTreeMap::from([
                    ("extendBars".to_string(), 7.0),
                    ("broken".to_string(), f64::INFINITY),
                    ("nan".to_string(), f64::NAN),
                ]),
                extra: BTreeMap::new(),
            }],
            scale_mode: Some("nonsense".to_string()),
            panel_visible: None,
            viewport: Some(SavedViewport {
                first: f64::NAN,
                count: 0,
                follow_latest: true,
                ..Default::default()
            }),
            last_screen: Some("nope".to_string()),
            extra: BTreeMap::new(),
        });
        settings.normalize();
        let chart = settings.market_chart.unwrap();
        assert_eq!(chart.schema_version, MARKET_CHART_SCHEMA_VERSION);
        assert_eq!(
            chart.indicators[0].parameters,
            BTreeMap::from([("extendBars".to_string(), 7.0)]),
            "non-finite params never reach the saved file"
        );
        assert_eq!(chart.indicators[0].order, 0, "array order is authoritative");
        assert!(chart.scale_mode.is_none());
        assert!(chart.last_screen.is_none());
        let viewport = chart.viewport.unwrap();
        assert_eq!(viewport.first, 0.0);
        assert_eq!(viewport.count, 10);
    }

    #[test]
    fn corrupt_main_recovers_from_last_valid_backup() {
        let path = test_path("backup-recover");
        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(backup_path(&path));
        let mut first = UiSettings::default();
        first.chart_timeframe = UiSettings::validate_chart_timeframe("45m");
        first.save_atomic(&path).unwrap();
        // Second save rotates the first valid file into `.bak`.
        let mut second = UiSettings::default();
        second.chart_timeframe = UiSettings::validate_chart_timeframe("1D");
        second.save_atomic(&path).unwrap();
        fs::write(&path, "{ broken").unwrap();
        let (loaded, report) = UiSettings::load_with_report(&path);
        assert!(report.is_none());
        assert_eq!(loaded.chart_timeframe.as_deref(), Some("45m"));
        let quarantined: Vec<_> = fs::read_dir(path.parent().unwrap())
            .unwrap()
            .filter_map(|entry| entry.ok())
            .filter(|entry| {
                entry
                    .file_name()
                    .to_string_lossy()
                    .contains("backup-recover")
                    && entry.file_name().to_string_lossy().contains(".corrupt-")
            })
            .collect();
        assert!(!quarantined.is_empty(), "corrupt main is quarantined");
        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(backup_path(&path));
        for entry in quarantined {
            let _ = fs::remove_file(entry.path());
        }
    }

    #[test]
    fn corrupt_main_and_backup_quarantine_and_report_error() {
        let path = test_path("quarantine");
        let backup = backup_path(&path);
        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(&backup);
        fs::write(&path, "{ broken main").unwrap();
        fs::write(&backup, "{ broken backup").unwrap();
        let (loaded, report) = UiSettings::load_with_report(&path);
        assert_eq!(loaded, UiSettings::default());
        assert!(report.as_deref().unwrap_or("").contains("quarantined"));
        assert!(!path.exists(), "corrupt main moved aside");
        assert!(backup.exists(), "corrupt backup never deleted");
        let _ = fs::remove_file(&backup);
    }

    #[test]
    fn settings_writer_store_now_and_flush_are_durable() {
        let path = test_path("writer");
        let _ = fs::remove_file(&path);
        let writer = SettingsWriter::new(path.clone());
        let mut settings = UiSettings::default();
        settings.chart_timeframe = UiSettings::validate_chart_timeframe("2h");
        writer.store_now(settings);
        assert_eq!(
            UiSettings::load(&path).chart_timeframe.as_deref(),
            Some("2h")
        );
        let mut trailing = writer.settings();
        trailing.chart_timeframe = UiSettings::validate_chart_timeframe("4h");
        writer.store(trailing);
        writer.flush();
        assert_eq!(
            UiSettings::load(&path).chart_timeframe.as_deref(),
            Some("4h")
        );
        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(backup_path(&path));
    }

    #[test]
    fn watchlists_pins_selected_symbol_and_extra_keys_roundtrip() {
        let path = test_path("watchlists");
        let _ = fs::remove_file(&path);
        fs::write(
            &path,
            r#"{
  "chart_timeframe": "45m",
  "watchlists": [
    { "name": "STOCK LIST OBR C1 C4", "symbols": ["NSE:KAYNES", "AVANTIFEED", "KAYNES"] }
  ],
  "active_watchlist": "All Stocks",
  "selected_symbol": "avantifeed",
  "pins": ["RELIANCE"],
  "custom_flag": true
}"#,
        )
        .unwrap();
        let mut loaded = UiSettings::load(&path);
        assert_eq!(loaded.chart_timeframe.as_deref(), Some("45m"));
        assert_eq!(loaded.active_watchlist.as_deref(), Some("All Symbols"));
        assert_eq!(loaded.selected_symbol.as_deref(), Some("AVANTIFEED"));
        assert_eq!(loaded.pinned_symbols, vec!["RELIANCE".to_string()]);
        assert_eq!(loaded.watchlists.len(), 1);
        assert_eq!(loaded.watchlists[0].name, "STOCK LIST OBR C1 C4");
        assert_eq!(
            loaded.watchlists[0].symbols,
            vec!["KAYNES".to_string(), "AVANTIFEED".to_string()]
        );

        loaded.watchlists.push(SavedWatchlist {
            name: "Morning Desk".to_string(),
            symbols: vec!["TCS".to_string()],
        });
        loaded.save_atomic(&path).unwrap();
        let reloaded = UiSettings::load(&path);
        assert_eq!(reloaded.watchlists.len(), 2);
        assert_eq!(
            reloaded.extra.get("custom_flag"),
            Some(&serde_json::Value::Bool(true))
        );
        let _ = fs::remove_file(&path);
    }

    #[test]
    fn volume_migration_seeds_v1_once_and_never_resurrects_v2_removal() {
        let path = test_path("volume-migration");
        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(backup_path(&path));

        // Legacy schema_version: 1 without Volume migrates to v2 with default Volume attached.
        fs::write(
            &path,
            r#"{
  "selected_symbol": "IFCI",
  "market_chart": {
    "schema_version": 1,
    "scale_mode": "log"
  }
}"#,
        )
        .unwrap();
        let migrated = UiSettings::load(&path);
        let chart = migrated.market_chart.as_ref().expect("migrated chart");
        assert_eq!(chart.schema_version, MARKET_CHART_SCHEMA_VERSION);
        assert_eq!(chart.indicators.len(), 1);
        assert_eq!(chart.indicators[0].id, "volume");
        assert_eq!(chart.indicators[0].name, "Vol");
        assert!(chart.indicators[0].visible);
        assert_eq!(
            chart.indicators[0].parameters.get("pane_height"),
            Some(&92.0)
        );

        // Deduplicates "Vol" / "volume" aliases during normalization.
        fs::write(
            &path,
            r#"{
  "market_chart": {
    "schema_version": 2,
    "indicators": [
      { "id": "volume", "name": "Volume", "visible": false, "parameters": { "pane_height": 124 } },
      { "name": "Vol", "visible": true }
    ]
  }
}"#,
        )
        .unwrap();
        let deduped = UiSettings::load(&path);
        let dchart = deduped.market_chart.as_ref().expect("deduped chart");
        assert_eq!(dchart.indicators.len(), 1);
        assert_eq!(dchart.indicators[0].id, "volume");
        assert_eq!(dchart.indicators[0].name, "Vol");
        assert!(!dchart.indicators[0].visible);
        assert_eq!(
            dchart.indicators[0].parameters.get("pane_height"),
            Some(&124.0)
        );

        // Explicit removal on schema_version: 2 persists as empty and stays removed across reopen.
        let mut removed = deduped;
        removed.market_chart.as_mut().unwrap().indicators.clear();
        removed.save_atomic(&path).unwrap();
        let reopened = UiSettings::load(&path);
        let rchart = reopened.market_chart.as_ref().expect("reopened v2 chart");
        assert_eq!(rchart.schema_version, 2);
        assert!(
            rchart.indicators.is_empty(),
            "removed Volume must never come back on restart"
        );

        // Legacy pre-version (v0) chart WITH other indicators still seeds the
        // once-implicit Volume exactly once.
        fs::write(
            &path,
            r#"{
  "market_chart": {
    "indicators": [
      { "name": "SMA", "visible": true, "parameters": { "period": 20 } }
    ]
  }
}"#,
        )
        .unwrap();
        let v0 = UiSettings::load(&path);
        let v0chart = v0.market_chart.as_ref().expect("v0 chart migrates");
        assert_eq!(v0chart.schema_version, MARKET_CHART_SCHEMA_VERSION);
        assert_eq!(v0chart.indicators.len(), 2);
        assert_eq!(v0chart.indicators[0].name, "SMA");
        assert_eq!(v0chart.indicators[1].id, "volume");
        assert!(v0chart.indicators[1].visible);

        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(backup_path(&path));
    }
}
