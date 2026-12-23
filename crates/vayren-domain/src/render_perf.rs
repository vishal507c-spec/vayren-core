//! Pure hardware-aware rendering policy, frame telemetry, OHLC-preserving
//! visual LOD aggregation, and direction-aware prefetch planning.
//!
//! Zero I/O, zero broker/strategy state, zero mutation of original candles.

use crate::market::MarketBar;

/// Target frame budget derived from monitor refresh rate (Hz).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct RefreshBudget {
    pub hz: u32,
    pub frame_us: u64,
    pub timer_ms: u64,
}

impl RefreshBudget {
    /// Map detected display refresh rate to the canonical budget tier.
    /// Common panels reporting `59 Hz` normalize cleanly to `60 Hz`.
    pub fn from_hz(raw_hz: u32) -> Self {
        let hz = match raw_hz {
            0..=62 => 60,
            63..=80 => 75,
            81..=100 => 90,
            101..=130 => 120,
            131..=154 => 144,
            _ => 165,
        };
        let frame_us = 1_000_000 / u64::from(hz);
        let timer_ms = (frame_us / 1_000).max(4);
        Self {
            hz,
            frame_us,
            timer_ms,
        }
    }
}

/// Adaptive rendering tier with hysteresis to prevent rapid mode flapping.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RenderTier {
    High,
    Balanced,
    LowPower,
    Suspended,
}

#[derive(Debug, Clone)]
pub struct AdaptiveRenderController {
    budget: RefreshBudget,
    tier: RenderTier,
    minimized: bool,
    over_budget_streak: u32,
    under_budget_streak: u32,
}

impl AdaptiveRenderController {
    pub fn new(raw_hz: u32) -> Self {
        Self {
            budget: RefreshBudget::from_hz(raw_hz),
            tier: RenderTier::High,
            minimized: false,
            over_budget_streak: 0,
            under_budget_streak: 0,
        }
    }

    pub fn budget(&self) -> RefreshBudget {
        self.budget
    }

    pub fn tier(&self) -> RenderTier {
        if self.minimized {
            RenderTier::Suspended
        } else {
            self.tier
        }
    }

    pub fn set_minimized(&mut self, minimized: bool) {
        self.minimized = minimized;
    }

    /// Update tier using hysteresis: 3 consecutive over-budget frames step
    /// down; 12 consecutive healthy frames (<75% budget) step back up.
    pub fn observe(&mut self, frame_us: u64, free_ram_ratio: Option<f32>) -> RenderTier {
        if self.minimized {
            return RenderTier::Suspended;
        }
        if free_ram_ratio.is_some_and(|r| r.is_finite() && r < 0.10) {
            self.tier = RenderTier::LowPower;
            self.over_budget_streak = 0;
            self.under_budget_streak = 0;
            return self.tier;
        }
        if frame_us > self.budget.frame_us {
            self.over_budget_streak = self.over_budget_streak.saturating_add(1);
            self.under_budget_streak = 0;
            if self.over_budget_streak >= 3 {
                self.tier = match self.tier {
                    RenderTier::High => RenderTier::Balanced,
                    RenderTier::Balanced | RenderTier::LowPower => RenderTier::LowPower,
                    RenderTier::Suspended => RenderTier::LowPower,
                };
                self.over_budget_streak = 0;
            }
        } else if frame_us * 4 <= self.budget.frame_us * 3 {
            self.under_budget_streak = self.under_budget_streak.saturating_add(1);
            self.over_budget_streak = 0;
            if self.under_budget_streak >= 12 {
                self.tier = match self.tier {
                    RenderTier::LowPower => RenderTier::Balanced,
                    RenderTier::Balanced | RenderTier::High => RenderTier::High,
                    RenderTier::Suspended => RenderTier::Balanced,
                };
                self.under_budget_streak = 0;
            }
        } else {
            self.over_budget_streak = 0;
            self.under_budget_streak = 0;
        }
        self.tier
    }
}

/// Zero-allocation fixed ring buffer capturing rolling frame durations (µs).
#[derive(Debug, Clone)]
pub struct FrameTelemetry {
    samples: [u64; 256],
    head: usize,
    len: usize,
    dropped: u64,
    budget_us: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct FrameStats {
    pub count: usize,
    pub p50_us: u64,
    pub p95_us: u64,
    pub p99_us: u64,
    pub worst_us: u64,
    pub avg_us: u64,
    pub dropped_frames: u64,
}

impl FrameTelemetry {
    pub fn new(raw_hz: u32) -> Self {
        Self {
            samples: [0; 256],
            head: 0,
            len: 0,
            dropped: 0,
            budget_us: RefreshBudget::from_hz(raw_hz).frame_us,
        }
    }

    pub fn record_us(&mut self, duration_us: u64) {
        self.samples[self.head] = duration_us;
        self.head = (self.head + 1) & 255;
        if self.len < 256 {
            self.len += 1;
        }
        if duration_us > self.budget_us {
            self.dropped = self.dropped.saturating_add(1);
        }
    }

    pub fn stats(&self) -> FrameStats {
        if self.len == 0 {
            return FrameStats {
                count: 0,
                p50_us: 0,
                p95_us: 0,
                p99_us: 0,
                worst_us: 0,
                avg_us: 0,
                dropped_frames: self.dropped,
            };
        }
        let mut buf = [0u64; 256];
        buf[..self.len].copy_from_slice(&self.samples[..self.len]);
        let slice = &mut buf[..self.len];
        slice.sort_unstable();
        let sum: u64 = slice.iter().sum();
        let n = self.len;
        FrameStats {
            count: n,
            p50_us: slice[((n - 1) * 50) / 100],
            p95_us: slice[((n - 1) * 95) / 100],
            p99_us: slice[((n - 1) * 99) / 100],
            worst_us: slice[n - 1],
            avg_us: sum / n as u64,
            dropped_frames: self.dropped,
        }
    }
}

/// One OHLC-preserving visual LOD bucket (never mutates original `MarketBar`s).
#[derive(Debug, Clone, PartialEq)]
pub struct LodCandle {
    pub start_idx: usize,
    pub end_idx: usize,
    pub open: f64,
    pub high: f64,
    pub low: f64,
    pub close: f64,
    pub volume: f64,
    pub first_time: String,
    pub last_time: String,
}

/// Aggregate sub-pixel candles into at most `max_buckets` OHLC-preserving bars.
/// Preserves exact `first open`, `highest high`, `lowest low`, `last close`,
/// chronological order, and underlying source timestamps.
pub fn aggregate_lod_candles(
    bars: &[MarketBar],
    start_idx: usize,
    max_buckets: usize,
) -> Vec<LodCandle> {
    if bars.is_empty() || max_buckets == 0 {
        return Vec::new();
    }
    if bars.len() <= max_buckets {
        return bars
            .iter()
            .enumerate()
            .map(|(i, b)| LodCandle {
                start_idx: start_idx + i,
                end_idx: start_idx + i,
                open: b.open,
                high: b.high,
                low: b.low,
                close: b.close,
                volume: if b.volume.is_finite() {
                    b.volume.max(0.0)
                } else {
                    0.0
                },
                first_time: b.time.clone(),
                last_time: b.time.clone(),
            })
            .collect();
    }
    let total = bars.len();
    let buckets = max_buckets.min(total);
    let mut out = Vec::with_capacity(buckets);
    for b_idx in 0..buckets {
        let lo = (b_idx * total) / buckets;
        let hi = (((b_idx + 1) * total) / buckets).max(lo + 1).min(total);
        let first = &bars[lo];
        let last = &bars[hi - 1];
        let mut max_h = first.high;
        let mut min_l = first.low;
        let mut vol_sum = 0.0f64;
        for bar in &bars[lo..hi] {
            if bar.high > max_h {
                max_h = bar.high;
            }
            if bar.low < min_l {
                min_l = bar.low;
            }
            if bar.volume.is_finite() {
                vol_sum += bar.volume.max(0.0);
            }
        }
        out.push(LodCandle {
            start_idx: start_idx + lo,
            end_idx: start_idx + hi - 1,
            open: first.open,
            high: max_h,
            low: min_l,
            close: last.close,
            volume: vol_sum,
            first_time: first.time.clone(),
            last_time: last.time.clone(),
        });
    }
    out
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PanDirection {
    Idle,
    Older,
    Newer,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PrefetchPlan {
    pub direction: PanDirection,
    pub generation: u64,
    pub start: usize,
    pub end: usize,
}

/// Pure direction-aware prefetch planner: cancels obsolete range on reversal.
#[derive(Debug, Clone, Default)]
pub struct DirectionPrefetcher {
    initialized: bool,
    last_first: f64,
    direction: PanDirection,
    generation: u64,
}

impl Default for PanDirection {
    fn default() -> Self {
        Self::Idle
    }
}

impl DirectionPrefetcher {
    pub fn plan(
        &mut self,
        first: f64,
        count: usize,
        total_bars: usize,
        overscan: usize,
    ) -> Option<PrefetchPlan> {
        if total_bars == 0 || count == 0 {
            return None;
        }
        if !self.initialized {
            self.initialized = true;
            self.last_first = first;
            return None;
        }
        let delta = first - self.last_first;
        self.last_first = first;
        let next_dir = if delta < -0.5 {
            PanDirection::Older
        } else if delta > 0.5 {
            PanDirection::Newer
        } else {
            return None;
        };
        if next_dir != self.direction {
            self.generation = self.generation.saturating_add(1);
            self.direction = next_dir;
        }
        let f = first.max(0.0).floor() as usize;
        let (start, end) = match next_dir {
            PanDirection::Older => {
                if f == 0 {
                    return None;
                }
                (f.saturating_sub(overscan), f)
            }
            PanDirection::Newer => {
                let right = f.saturating_add(count).min(total_bars);
                if right >= total_bars {
                    return None;
                }
                (right, right.saturating_add(overscan).min(total_bars))
            }
            PanDirection::Idle => return None,
        };
        (end > start).then_some(PrefetchPlan {
            direction: next_dir,
            generation: self.generation,
            start,
            end,
        })
    }

    pub fn generation(&self) -> u64 {
        self.generation
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn mk_bar(i: usize, o: f64, h: f64, l: f64, c: f64, v: f64) -> MarketBar {
        MarketBar {
            time: format!("2026-06-10 09:{:02}:00", i % 60),
            open: o,
            high: h,
            low: l,
            close: c,
            volume: v,
        }
    }

    #[test]
    fn refresh_budgets_and_hysteresis_cover_all_rates() {
        assert_eq!(RefreshBudget::from_hz(59).hz, 60);
        assert_eq!(RefreshBudget::from_hz(60).timer_ms, 16);
        assert_eq!(RefreshBudget::from_hz(75).timer_ms, 13);
        assert_eq!(RefreshBudget::from_hz(90).timer_ms, 11);
        assert_eq!(RefreshBudget::from_hz(120).timer_ms, 8);
        assert_eq!(RefreshBudget::from_hz(144).timer_ms, 6);
        assert_eq!(RefreshBudget::from_hz(165).timer_ms, 6);

        let mut ctl = AdaptiveRenderController::new(60);
        assert_eq!(ctl.tier(), RenderTier::High);
        // 2 slow frames do NOT flap yet
        assert_eq!(ctl.observe(20_000, Some(0.5)), RenderTier::High);
        assert_eq!(ctl.observe(20_000, Some(0.5)), RenderTier::High);
        // 3rd consecutive slow frame steps down cleanly
        assert_eq!(ctl.observe(20_000, Some(0.5)), RenderTier::Balanced);
        // Low RAM jumps straight to LowPower
        assert_eq!(ctl.observe(5_000, Some(0.05)), RenderTier::LowPower);
        // Minimized suspends rendering
        ctl.set_minimized(true);
        assert_eq!(ctl.tier(), RenderTier::Suspended);
        ctl.set_minimized(false);
        // 12 healthy frames recover one tier
        for _ in 0..12 {
            ctl.observe(8_000, Some(0.5));
        }
        assert_eq!(ctl.tier(), RenderTier::Balanced);
    }

    #[test]
    fn lod_preserves_exact_ohlcv_and_timestamps() {
        let bars = vec![
            mk_bar(0, 100.0, 105.0, 99.0, 102.0, 10.0),
            mk_bar(1, 102.0, 112.0, 101.0, 104.0, 20.0),
            mk_bar(2, 104.0, 106.0, 94.0, 98.0, 30.0),
            mk_bar(3, 98.0, 103.0, 97.0, 101.5, 40.0),
        ];
        let exact = aggregate_lod_candles(&bars, 10, 4);
        assert_eq!(exact.len(), 4);
        assert_eq!(exact[0].start_idx, 10);
        assert_eq!(exact[3].end_idx, 13);

        let merged = aggregate_lod_candles(&bars, 10, 2);
        assert_eq!(merged.len(), 2);
        assert_eq!(merged[0].open, 100.0);
        assert_eq!(merged[0].high, 112.0);
        assert_eq!(merged[0].low, 99.0);
        assert_eq!(merged[0].close, 104.0);
        assert_eq!(merged[0].volume, 30.0);
        assert_eq!(merged[0].first_time, bars[0].time);
        assert_eq!(merged[0].last_time, bars[1].time);
        assert_eq!(merged[1].open, 104.0);
        assert_eq!(merged[1].high, 106.0);
        assert_eq!(merged[1].low, 94.0);
        assert_eq!(merged[1].close, 101.5);
        assert_eq!(merged[1].volume, 70.0);
    }

    #[test]
    fn telemetry_and_direction_prefetcher_work_without_alloc_or_drift() {
        let mut tel = FrameTelemetry::new(60);
        for i in 1..=256 {
            tel.record_us(i * 100);
        }
        let s = tel.stats();
        assert_eq!(s.count, 256);
        assert_eq!(s.worst_us, 25_600);
        assert!(s.p50_us <= s.p95_us && s.p95_us <= s.p99_us);
        assert!(s.dropped_frames > 0);

        let mut pf = DirectionPrefetcher::default();
        // First observation seeds the baseline without triggering speculative work.
        assert!(pf.plan(500.0, 100, 2000, 200).is_none());
        let older2 = pf.plan(480.0, 100, 2000, 200).unwrap();
        assert_eq!(older2.direction, PanDirection::Older);
        assert_eq!((older2.start, older2.end), (280, 480));
        let g1 = older2.generation;
        let newer = pf.plan(520.0, 100, 2000, 200).unwrap();
        assert_eq!(newer.direction, PanDirection::Newer);
        assert!(newer.generation > g1);
    }
}
