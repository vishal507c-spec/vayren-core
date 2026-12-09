//! Window restore policy tests: first launch, saved bounds, DPI changes,
//! monitor changes, taskbars and corrupt records.

use vayren_shell::window_geometry::{plan_restore, plan_with_frame, FrameSize, Rect, SavedWindow};

const FRAME_96: FrameSize = FrameSize {
    width: 16,
    height: 39,
};

fn work(width: i32, height: i32) -> Rect {
    Rect {
        x: 0,
        y: 0,
        width,
        height,
    }
}

fn saved(
    x: i32,
    y: i32,
    width: i32,
    height: i32,
    maximized: bool,
    scale_factor: f32,
) -> SavedWindow {
    SavedWindow {
        x,
        y,
        width,
        height,
        maximized,
        scale_factor,
    }
}

#[test]
fn first_launch_is_maximized_with_fitting_restore_bounds() {
    let plan = plan_with_frame(None, work(1280, 720), 1.0, FRAME_96);
    assert!(plan.maximized);
    let placement = plan.placement.expect("restore bounds for un-maximize");
    // 90% of 1280x720, but never below the 1024x640 logical minimum.
    assert_eq!(placement.x, 64);
    assert_eq!(placement.y, 20);
    assert_eq!(placement.logical_width, 1136.0);
    assert_eq!(placement.logical_height, 640.0);
}

#[test]
fn the_original_oversized_restore_rect_opens_maximized() {
    // Real measured state from the reported bug: 1294x837 normal rect on a
    // 1280x720 screen, 66 px right / 168 px bottom off-screen.
    let bug = saved(51, 51, 1294, 837, false, 1.0);
    let plan = plan_with_frame(Some(&bug), work(1280, 720), 1.0, FRAME_96);
    assert!(plan.maximized, "screen-larger geometry fails safe");
    let placement = plan.placement.expect("sane restore bounds");
    assert!(placement.logical_width <= 1280.0);
    assert!(placement.logical_height <= 720.0);
    assert_eq!(placement.logical_height, 640.0);
}

#[test]
fn a_usable_saved_rect_is_restored_in_place() {
    let record = saved(100, 20, 1100, 700, false, 1.0);
    let plan = plan_with_frame(Some(&record), work(1280, 720), 1.0, FRAME_96);
    assert!(!plan.maximized);
    let placement = plan.placement.expect("saved bounds");
    assert_eq!(placement.x, 100);
    assert_eq!(placement.y, 20);
    assert_eq!(placement.logical_width, 1084.0);
    assert_eq!(placement.logical_height, 661.0);
}

#[test]
fn off_screen_coordinates_are_pulled_back_into_the_work_area() {
    let record = saved(5000, 5000, 1100, 700, false, 1.0);
    let plan = plan_with_frame(Some(&record), work(1280, 720), 1.0, FRAME_96);
    assert!(!plan.maximized);
    let placement = plan.placement.expect("clamped bounds");
    assert_eq!(placement.x, 180);
    assert_eq!(placement.y, 20);
}

#[test]
fn exact_work_area_fit_is_not_rejected() {
    let record = saved(0, 0, 1280, 720, false, 1.0);
    let plan = plan_with_frame(Some(&record), work(1280, 720), 1.0, FRAME_96);
    assert!(!plan.maximized);
    let placement = plan.placement.expect("exact fit");
    assert_eq!(placement.x, 0);
    assert_eq!(placement.y, 0);
    assert_eq!(placement.logical_width, 1264.0);
    assert_eq!(placement.logical_height, 681.0);
}

#[test]
fn a_taskbar_reduces_the_work_area_and_can_force_the_safe_fallback() {
    let taskbar_work = Rect {
        x: 0,
        y: 0,
        width: 1280,
        height: 680,
    };
    let record = saved(90, 0, 1100, 700, false, 1.0);
    let plan = plan_with_frame(Some(&record), taskbar_work, 1.0, FRAME_96);
    assert!(
        plan.maximized,
        "700 px tall window cannot fit 680 px work area"
    );
    let placement = plan.placement.expect("fallback restore bounds");
    assert!(placement.y >= 0);
    assert!(placement.logical_height <= 680.0);
}

#[test]
fn a_low_taskbar_position_is_clamped_above_it() {
    let taskbar_work = Rect {
        x: 0,
        y: 0,
        width: 1280,
        height: 1040,
    };
    let record = saved(100, 400, 1100, 700, false, 1.0);
    let plan = plan_with_frame(Some(&record), taskbar_work, 1.0, FRAME_96);
    assert!(!plan.maximized);
    let placement = plan.placement.expect("clamped bounds");
    assert_eq!(placement.x, 100);
    assert_eq!(placement.y, 340);
}

#[test]
fn logical_size_survives_a_dpi_change() {
    // 3000x2000 outer at 200% = 1500x1000 logical. Restoring at 100% must
    // keep the same logical size, not the old physical pixels.
    let record = saved(100, 60, 3000, 2000, false, 2.0);
    let plan = plan_with_frame(Some(&record), work(1920, 1080), 1.0, FRAME_96);
    assert!(!plan.maximized);
    let placement = plan.placement.expect("scaled bounds");
    assert_eq!(placement.logical_width, 1484.0);
    assert_eq!(placement.logical_height, 961.0);
    assert_eq!(placement.x, 100);
    assert_eq!(placement.y, 60);
}

#[test]
fn a_dpi_increase_that_no_longer_fits_falls_back_to_maximized() {
    let record = saved(100, 60, 3000, 2000, false, 2.0);
    let frame_125 = FrameSize {
        width: 20,
        height: 49,
    };
    let plan = plan_with_frame(Some(&record), work(1920, 1080), 1.25, frame_125);
    assert!(plan.maximized);
    assert!(plan.placement.is_some());
}

#[test]
fn a_secondary_monitor_with_negative_coordinates_is_supported() {
    let secondary = Rect {
        x: -1920,
        y: 0,
        width: 1920,
        height: 1040,
    };
    let record = saved(-1800, 100, 1100, 700, false, 1.0);
    let plan = plan_with_frame(Some(&record), secondary, 1.0, FRAME_96);
    assert!(!plan.maximized);
    let placement = plan.placement.expect("secondary bounds");
    assert_eq!(placement.x, -1800);
    assert_eq!(placement.y, 100);
}

#[test]
fn a_tiny_saved_window_is_grown_to_the_shell_minimum() {
    let record = saved(100, 100, 400, 300, false, 1.0);
    let plan = plan_with_frame(Some(&record), work(1920, 1080), 1.0, FRAME_96);
    assert!(!plan.maximized);
    let placement = plan.placement.expect("grown bounds");
    assert_eq!(placement.logical_width, 1024.0);
    assert_eq!(placement.logical_height, 640.0);
    assert!(placement.x + 1040 <= 1920);
    assert!(placement.y + 679 <= 1080);
}

#[test]
fn corrupt_records_never_reach_the_window_manager() {
    for record in [
        saved(10, 10, 0, 700, false, 1.0),
        saved(10, 10, 1100, -1, false, 1.0),
        saved(10, 10, 1100, 700, false, f32::NAN),
        saved(10, 10, 1100, 700, false, 0.0),
        saved(10, 10, 1100, 700, false, 99.0),
        saved(i32::MAX, 10, 1100, 700, false, 1.0),
    ] {
        let plan = plan_with_frame(Some(&record), work(1280, 720), 1.0, FRAME_96);
        assert!(plan.maximized, "corrupt record must fail safe");
        let placement = plan.placement.expect("fallback bounds");
        assert!(placement.x >= 0);
        assert!(placement.y >= 0);
        assert!(placement.logical_width >= 1024.0);
        assert!(placement.logical_height >= 640.0);
    }
}

#[test]
fn saved_maximized_state_is_preserved_with_restore_bounds() {
    let record = saved(100, 20, 1100, 700, true, 1.0);
    let plan = plan_with_frame(Some(&record), work(1280, 720), 1.0, FRAME_96);
    assert!(plan.maximized);
    let placement = plan.placement.expect("restore bounds");
    assert_eq!(placement.x, 100);
    assert_eq!(placement.y, 20);
    assert_eq!(placement.logical_width, 1084.0);
}

#[test]
fn a_work_area_below_the_shell_minimum_only_allows_maximized() {
    let plan = plan_with_frame(None, work(1000, 600), 1.0, FRAME_96);
    assert!(plan.maximized);
    assert!(plan.placement.is_none());
}

#[test]
fn the_real_monitor_query_returns_a_safe_plan() {
    // Exercises the Win32 work-area path without assuming this machine's
    // resolution. First launch must always be a valid maximized plan.
    let plan = plan_restore(None);
    assert!(plan.maximized);
    #[cfg(windows)]
    if let Some(placement) = plan.placement {
        assert!(placement.logical_width >= 1024.0);
        assert!(placement.logical_height >= 640.0);
    }
}
