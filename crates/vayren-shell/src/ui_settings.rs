//! Desktop UI settings for the VAYREN client (vayren-shell).
//!
//! Storage: `%USERPROFILE%\.vayren\ui_settings.json` (on other platforms the
//! home directory is used). Atomic write: the JSON is serialized to a sibling
//! temp file and `fs::rename`d over the target, so a crash mid-save can
//! never corrupt the previous settings file.

use std::collections::{BTreeMap, HashSet};
use std::fs;
use std::io;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

/// MARKET chart timeframes the desktop client persists and restores. Same
/// set the backend `available_timeframes` list offers; an unsupported saved
/// value falls back to the backend default (see [`UiSettings::load`]).
pub const SUPPORTED_MARKET_TIMEFRAMES: [&str; 7] = ["15m", "30m", "45m", "1h", "2h", "4h", "1D"];

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct SavedWatchlist {
    pub name: String,
    #[serde(default)]
    pub symbols: Vec<String>,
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
    }

    /// Load settings from `path`. Unreadable or corrupt files fall back to
    /// the default, and an unsupported saved timeframe is dropped to
    /// `None` — both cases keep the backend default.
    pub fn load(path: &Path) -> UiSettings {
        let Ok(text) = fs::read_to_string(path) else {
            return UiSettings::default();
        };
        let Ok(mut settings) = serde_json::from_str::<UiSettings>(&text) else {
            return UiSettings::default();
        };
        settings.normalize();
        settings
    }

    /// Atomically write settings: serialize to `<target>.tmp` in the target
    /// directory, then `fs::rename` over the target. The temp name is
    /// derived from the target so concurrent writers to different files
    /// cannot race on a shared name.
    pub fn save_atomic(&self, path: &Path) -> io::Result<()> {
        let mut clean = self.clone();
        clean.normalize();
        let dir = path.parent().unwrap_or_else(|| Path::new("."));
        fs::create_dir_all(dir)?;
        let body = serde_json::to_string_pretty(&clean).unwrap_or_else(|_| "{}".to_string());
        let tmp = dir.join(format!(
            "{}.tmp",
            path.file_name()
                .unwrap_or_else(|| path.as_os_str())
                .to_string_lossy()
        ));
        fs::write(&tmp, body)?;
        // Older-Windows `fs::rename` refuses when the target exists; remove
        // and retry so the save still lands.
        if fs::rename(&tmp, path).is_err() {
            let _ = fs::remove_file(path);
            fs::rename(&tmp, path)?;
        }
        Ok(())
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
}
