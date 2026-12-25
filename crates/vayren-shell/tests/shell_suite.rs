//! Consolidated integration test binary for `vayren-shell`.
//!
//! Includes all 18 original `tests/*.rs` files at their existing paths
//! (`autotests = false` in `Cargo.toml`) so Cargo compiles and links
//! `vayren_shell` + Slint **once** instead of 18 times, with zero change
//! to test coverage, `include_str!` paths, or production UI architecture.

#[path = "download_ui_render.rs"]
mod download_ui_render;

#[path = "history_start_tooltip.rs"]
mod history_start_tooltip;

#[path = "obr_threshold_decimal_settings.rs"]
mod obr_threshold_decimal_settings;

#[path = "lab_config_render.rs"]
mod lab_config_render;

#[path = "lab_perf.rs"]
mod lab_perf;


#[path = "lab_rank_scroll_fast.rs"]
mod lab_rank_scroll_fast;

#[path = "lab_scroll.rs"]
mod lab_scroll;

#[path = "lab_select.rs"]
mod lab_select;

#[path = "lab_stock_row_render.rs"]
mod lab_stock_row_render;

#[path = "live_event_time_column.rs"]
mod live_event_time_column;

#[path = "live_render_snapshot.rs"]
mod live_render_snapshot;

#[path = "live_stock_row_render.rs"]
mod live_stock_row_render;

#[path = "live_ui_defects_regression.rs"]
mod live_ui_defects_regression;

#[path = "live_watchlist_from_saved_universe.rs"]
mod live_watchlist_from_saved_universe;

#[path = "market_watchlist_render.rs"]
mod market_watchlist_render;

#[path = "render_app.rs"]
mod render_app;

#[path = "render_market_app.rs"]
mod render_market_app;

#[path = "render_matrix.rs"]
mod render_matrix;

#[path = "start_stop_optimization.rs"]
mod start_stop_optimization;

#[path = "system_render_snapshot.rs"]
mod system_render_snapshot;

#[path = "window_geometry.rs"]
mod window_geometry;
