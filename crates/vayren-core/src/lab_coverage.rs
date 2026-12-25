//! Strategy Lab data-completeness facts (section 02 `DATA COMPLETENESS`).
//!
//! The Lab config card shows one honest number: how much of the REQUESTED
//! window the store actually holds for the SELECTED universe. The math is
//! domain math, so it lives in the Rust kernel (`AI_ENTRY.md` §1) and the Python
//! side only counts real rows — it never derives a percentage.
//!
//! Two rules this module exists to enforce:
//!
//! 1. **No invented expectations.** `expected_bars` counts the bars a
//!    Mon–Fri session grid over `[start, end]` can hold at one timeframe. It
//!    never guesses 100% and never invents a minimum.
//! 2. **Unknown stays unknown.** A caller that has no measurement passes
//!    `bars_expected == 0`; [`coverage_facts`] then reports `pct == 0` with
//!    `measured == false`, and the UI hides the strip instead of painting a
//!    fake `0%`.
//!
//! The weekday/holiday rule is [`crate::download`]'s — reused, never
//! reimplemented.

use crate::download::{is_trading_day, SECONDS_PER_DAY};
use std::collections::HashSet;

/// Session length in seconds: 09:15 → 15:30 inclusive-open window, the same
/// bounds the aggregate kernel anchors on (`anchor_seconds("09:15")`).
pub const SESSION_SECS: i64 = (15 * 3600 + 30 * 60) - (9 * 3600 + 15 * 60);

/// Raw measured counts for one Lab coverage probe. Every field is a count the
/// caller actually read — none of them is a display value.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct CoverageInput {
    /// Symbols in the current selection.
    pub symbols_total: u32,
    /// Selected symbols that hold AT LEAST ONE bar inside the window. A stock
    /// listed after the window opened is normal, so this is a data-presence
    /// question, never a "not enough history" judgement.
    pub symbols_covering: u32,
    /// Bars actually present in the window across the probed symbols.
    pub bars_present: u64,
    /// Bars the window can hold at the selected timeframe
    /// ([`expected_bars`]); `0` means "not measured".
    pub bars_expected: u64,
    /// Interior holes between the first and last present bar of a symbol.
    pub gaps: u32,
    /// The probe covered a bounded sample, not the whole selection.
    pub sampled: bool,
    /// How many symbols the probe actually read (`sampled` is derived from
    /// this being less than `symbols_total`, never guessed).
    pub symbols_probed: u32,
    /// Selected symbols that could not be resolved to a store instrument
    /// at all (identity failure — never "no data").
    pub resolution_errors: u32,
    /// Probed symbols whose store read failed (never "no data").
    pub read_errors: u32,
}

/// The presentation-ready facts. `pct` is an integer percentage because the UI
/// has no float formatting (Slint 1.17) — the decimal the mock showed is
/// dropped, not rounded into a lie.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct CoverageFacts {
    /// Integer percent 0–100; `0` whenever `bars_expected == 0`.
    pub pct: u8,
    pub present: u64,
    pub expected: u64,
    pub gaps: u32,
    /// Selected symbols with NO data at all inside the window — the real
    /// "these stocks cannot be tested" count. CONFIRMED missing only:
    /// sampled-unchecked symbols are never counted here.
    pub short_history: u32,
    pub sampled: bool,
    /// False when the caller measured nothing; the strip must stay hidden.
    pub measured: bool,
    /// How many symbols the probe actually read.
    pub symbols_probed: u32,
    /// Total symbols in the selection this measurement describes.
    pub symbols_total: u32,
    /// Checked symbols holding data inside the window.
    pub with_data: u32,
    /// Checked symbols confirmed to hold NO data inside the window.
    pub missing_confirmed: u32,
    /// Selected symbols the probe has not checked yet (sampled remainder
    /// plus nothing else) — pending, never "missing".
    pub unchecked: u32,
    /// Selected symbols that failed identity resolution.
    pub unresolved: u32,
    /// Checked symbols whose store read failed.
    pub read_errors: u32,
}

impl CoverageFacts {
    /// Probed symbols WITH data inside the window. (This used to return
    /// the probed count itself, so a 24-symbol sample of 523 read as
    /// "24 OF 24 PROBED" — a completeness claim nobody measured.)
    pub fn symbols_covered_of(&self) -> u32 {
        self.with_data
    }

    /// Verification progress 0–100: checked share of the whole selection.
    /// This is the strip's bar semantics — "how much of the universe has
    /// been verified" — distinct from the anchor symbol's bar density.
    pub fn checked_pct(&self) -> u8 {
        if self.symbols_total == 0 {
            return 0;
        }
        (self.symbols_probed.saturating_mul(100) / self.symbols_total).min(100) as u8
    }
}

/// Derive the facts from measured counts.
///
/// `pct` is `present / expected` capped at 100. `expected == 0` yields
/// `pct == 0` and `measured == false` — never 100, never a fabricated 0% bar.
pub fn coverage_facts(input: &CoverageInput) -> CoverageFacts {
    let measured = input.bars_expected > 0;
    let pct = if measured {
        let ratio = input.bars_present.saturating_mul(100) / input.bars_expected;
        ratio.min(100) as u8
    } else {
        0
    };
    // Truthful categories (mutually exclusive, reconciling to the total):
    // unresolved (identity) + checked (with_data / missing / read_errors)
    // + unchecked (mapped but not yet probed) == symbols_total.
    // `symbols_covering` counts ONLY probed symbols with data, so missing
    // can never be derived as total - covering (that classified every
    // unchecked sampled symbol as "no data").
    let probed = input.symbols_probed.min(input.symbols_total);
    let with_data = input.symbols_covering.min(probed);
    let read_errors = input.read_errors.min(probed - with_data);
    let missing_confirmed = probed - with_data - read_errors;
    let unresolved = input.resolution_errors.min(input.symbols_total);
    let unchecked = input
        .symbols_total
        .saturating_sub(unresolved)
        .saturating_sub(probed);
    CoverageFacts {
        pct,
        present: input.bars_present,
        expected: input.bars_expected,
        gaps: input.gaps,
        short_history: missing_confirmed,
        sampled: input.sampled,
        symbols_probed: input.symbols_probed,
        symbols_total: input.symbols_total,
        with_data,
        missing_confirmed,
        unchecked,
        unresolved,
        read_errors,
        measured,
    }
}

/// Bars a Mon–Fri session grid can hold over the inclusive day range
/// `[start_days, end_days]` at `tf_secs`.
///
/// Intraday: trading days × `SESSION_SECS / tf_secs` (floor — a partial bucket
/// is not a bar). Daily and above: one bar per trading day, so a weekly
/// timeframe yields `days / 7`. `end_days < start_days` or a non-positive
/// timeframe yields 0 (an empty window expects nothing).
pub fn expected_bars(
    start_days: i64,
    end_days: i64,
    tf_secs: i64,
    holidays: &HashSet<String>,
) -> u64 {
    if tf_secs <= 0 || end_days < start_days {
        return 0;
    }
    let trading = trading_days_between(start_days, end_days, holidays);
    if tf_secs >= SECONDS_PER_DAY {
        let days_per_bar = (tf_secs / SECONDS_PER_DAY).max(1) as u64;
        return trading / days_per_bar;
    }
    let bars_per_day = SESSION_SECS / tf_secs;
    if bars_per_day <= 0 {
        return 0;
    }
    trading.saturating_mul(bars_per_day as u64)
}

/// Mon–Fri days in the inclusive range, minus any holiday in `holidays`.
fn trading_days_between(start_days: i64, end_days: i64, holidays: &HashSet<String>) -> u64 {
    let mut count = 0u64;
    let mut day = start_days;
    while day <= end_days {
        if is_trading_day(day, holidays) {
            count += 1;
        }
        day += 1;
    }
    count
}

#[cfg(test)]
mod tests {
    use super::*;

    fn full() -> CoverageInput {
        CoverageInput {
            symbols_total: 3,
            symbols_covering: 3,
            bars_present: 940,
            bars_expected: 1000,
            gaps: 1,
            sampled: false,
            symbols_probed: 3,
            resolution_errors: 0,
            read_errors: 0,
        }
    }

    #[test]
    fn zero_expected_is_unmeasured_not_a_zero_percent_bar() {
        let facts = coverage_facts(&CoverageInput::default());
        assert!(!facts.measured);
        assert_eq!(facts.pct, 0);
        assert_eq!(facts.expected, 0);
    }

    #[test]
    fn full_coverage_is_one_hundred() {
        let facts = coverage_facts(&full());
        assert!(facts.measured);
        assert_eq!(facts.pct, 94);
        assert_eq!(facts.present, 940);
        assert_eq!(facts.gaps, 1);
    }

    #[test]
    fn present_above_expected_is_capped_at_one_hundred() {
        let facts = coverage_facts(&CoverageInput {
            bars_present: 5000,
            ..full()
        });
        assert_eq!(facts.pct, 100);
    }

    #[test]
    fn short_history_is_the_symbols_that_do_not_reach_the_window() {
        // Fully checked selection: 7 of 10 probed hold data, 3 confirmed
        // missing — and nothing is left unchecked.
        let facts = coverage_facts(&CoverageInput {
            symbols_total: 10,
            symbols_covering: 7,
            symbols_probed: 10,
            sampled: false,
            ..full()
        });
        assert_eq!(facts.short_history, 3);
        assert_eq!(facts.missing_confirmed, 3);
        assert_eq!(facts.unchecked, 0);
    }

    #[test]
    fn short_history_never_underflows_when_all_symbols_cover() {
        let facts = coverage_facts(&CoverageInput {
            symbols_total: 2,
            symbols_covering: 5,
            ..full()
        });
        assert_eq!(facts.short_history, 0);
    }

    #[test]
    fn sampled_probe_never_classifies_unchecked_as_missing() {
        // 523 selected, 24 probed, all 24 hold data: the other 499 are
        // UNCHECKED, not missing (the screenshot defect).
        let facts = coverage_facts(&CoverageInput {
            symbols_total: 523,
            symbols_covering: 24,
            symbols_probed: 24,
            sampled: true,
            bars_present: 4828,
            bars_expected: 4828,
            ..full()
        });
        assert_eq!(facts.with_data, 24);
        assert_eq!(facts.missing_confirmed, 0);
        assert_eq!(facts.short_history, 0);
        assert_eq!(facts.unchecked, 499);
        assert_eq!(facts.checked_pct(), 4);
    }

    #[test]
    fn partial_sample_counts_missing_only_among_checked() {
        let facts = coverage_facts(&CoverageInput {
            symbols_total: 523,
            symbols_covering: 20,
            symbols_probed: 24,
            sampled: true,
            ..full()
        });
        assert_eq!(facts.with_data, 20);
        assert_eq!(facts.missing_confirmed, 4);
        assert_eq!(facts.unchecked, 499);
        assert_eq!(
            facts.with_data + facts.missing_confirmed + facts.unchecked + facts.unresolved,
            523
        );
    }

    #[test]
    fn full_verification_reconciles_to_the_total() {
        let facts = coverage_facts(&CoverageInput {
            symbols_total: 523,
            symbols_covering: 500,
            symbols_probed: 520,
            sampled: false,
            resolution_errors: 2,
            read_errors: 1,
            ..full()
        });
        assert_eq!(facts.with_data, 500);
        assert_eq!(facts.missing_confirmed, 19);
        assert_eq!(facts.read_errors, 1);
        assert_eq!(facts.unresolved, 2);
        assert_eq!(facts.unchecked, 1);
        assert_eq!(
            facts.with_data
                + facts.missing_confirmed
                + facts.read_errors
                + facts.unresolved
                + facts.unchecked,
            523
        );
        assert_eq!(facts.checked_pct(), 99);
    }

    #[test]
    fn sampled_propagates() {
        assert!(
            coverage_facts(&CoverageInput {
                sampled: true,
                ..full()
            })
            .sampled
        );
        assert!(!coverage_facts(&full()).sampled);
    }

    #[test]
    fn expected_bars_counts_weekday_sessions_only() {
        // 2026-01-05 (Mon) → 2026-01-09 (Fri) is five sessions, two weekends
        // inside the calendar range would otherwise inflate the count.
        let holidays: HashSet<String> = HashSet::new();
        let start = 20_458; // 2026-01-05 (Mon)
        let end = start + 4; // 2026-01-09
        let fifteen_min = 900;
        assert_eq!(
            expected_bars(start, end, fifteen_min, &holidays),
            5 * (SESSION_SECS / 900) as u64
        );
        // A Sat→Sun range holds nothing.
        assert_eq!(
            expected_bars(start + 5, start + 6, fifteen_min, &holidays),
            0
        );
    }

    #[test]
    fn daily_timeframe_is_one_bar_per_session() {
        let holidays: HashSet<String> = HashSet::new();
        let start = 20_458; // 2026-01-05 (Mon) Mon
                            // 2026-01-05 (Mon) → 2026-01-16 (Fri): ten sessions, not twelve days.
        assert_eq!(
            expected_bars(start, start + 11, SECONDS_PER_DAY, &holidays),
            10
        );
    }

    #[test]
    fn expected_bars_rejects_an_inverted_or_invalid_window() {
        let holidays: HashSet<String> = HashSet::new();
        assert_eq!(expected_bars(20_458, 20_451, 900, &holidays), 0);
        assert_eq!(expected_bars(20_458, 20_461, 0, &holidays), 0);
        assert_eq!(expected_bars(20_458, 20_461, -900, &holidays), 0);
    }
}
