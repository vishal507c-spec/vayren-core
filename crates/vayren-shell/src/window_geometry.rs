//! Desktop window placement: restore the user's last normal window bounds,
//! clamped into the current monitor's visible work area.
//!
//! Saved bounds are the *outer* window rectangle in physical pixels plus the
//! DPI scale in effect when they were captured. On restore the user's logical
//! size is preserved (so a DPI change does not shrink or grow the window),
//! converted to the current monitor's scale, and clamped inside its work area
//! (taskbar excluded). Geometry that cannot be made reachable — corrupt,
//! larger than the work area, on a monitor that no longer exists — falls back
//! to a maximized window with sane restore bounds.
//!
//! The first launch has no saved bounds and opens maximized.

use serde::{Deserialize, Serialize};

/// Matches `min-width` in `ui/app.slint`. A normal window narrower than this
/// cannot be created, so the planner must keep it inside the work area too.
pub const MIN_LOGICAL_WIDTH: f32 = 1024.0;
/// Matches `min-height` in `ui/app.slint`.
pub const MIN_LOGICAL_HEIGHT: f32 = 640.0;
/// First-launch restore size (the app's Slint `preferred-width`/`height`).
pub const PREFERRED_LOGICAL_WIDTH: f32 = 1280.0;
pub const PREFERRED_LOGICAL_HEIGHT: f32 = 800.0;

const MIN_SCALE_FACTOR: f32 = 0.5;
const MAX_SCALE_FACTOR: f32 = 4.0;
const MAX_COORD: i32 = 1_000_000;
const MAX_SAVED_SIZE: i32 = 100_000;
/// Keep a first-launch restore window inside 90% of the work area, so the
/// title bar and all resize edges stay reachable after un-maximizing.
const DEFAULT_WORK_AREA_FRACTION: f32 = 0.9;

/// Outer window rectangle in physical screen pixels.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Rect {
    pub x: i32,
    pub y: i32,
    pub width: i32,
    pub height: i32,
}

impl Rect {
    pub const fn right(self) -> i32 {
        self.x.saturating_add(self.width)
    }

    pub const fn bottom(self) -> i32 {
        self.y.saturating_add(self.height)
    }

    fn is_valid(self) -> bool {
        self.width > 0 && self.height > 0
    }
}

/// Non-client frame size (borders + caption) in physical pixels.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct FrameSize {
    pub width: i32,
    pub height: i32,
}

/// Persisted window state. `x`/`y`/`width`/`height` are the outer rectangle
/// in physical pixels; `scale_factor` is the DPI scale at capture time.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct SavedWindow {
    pub x: i32,
    pub y: i32,
    pub width: i32,
    pub height: i32,
    #[serde(default)]
    pub maximized: bool,
    #[serde(default = "default_scale_factor")]
    pub scale_factor: f32,
}

fn default_scale_factor() -> f32 {
    1.0
}

impl SavedWindow {
    /// Drop obviously corrupt records; a missing field or bad scale disables
    /// geometry restore rather than placing the window at nonsense coordinates.
    pub fn normalized(self) -> Option<Self> {
        if self.width <= 0
            || self.height <= 0
            || self.width > MAX_SAVED_SIZE
            || self.height > MAX_SAVED_SIZE
        {
            return None;
        }
        if self.x.abs() > MAX_COORD || self.y.abs() > MAX_COORD {
            return None;
        }
        if !self.scale_factor.is_finite()
            || !(MIN_SCALE_FACTOR..=MAX_SCALE_FACTOR).contains(&self.scale_factor)
        {
            return None;
        }
        Some(self)
    }

    /// Saved outer rectangle, when the record has usable dimensions.
    pub fn outer_rect(&self) -> Option<Rect> {
        let rect = Rect {
            x: self.x,
            y: self.y,
            width: self.width,
            height: self.height,
        };
        rect.is_valid().then_some(rect)
    }
}

/// Normal (non-maximized) placement to apply before showing the window.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct NormalPlacement {
    /// Outer window position in physical screen pixels.
    pub x: i32,
    pub y: i32,
    /// Inner (client) size in logical pixels, as Slint expects.
    pub logical_width: f32,
    pub logical_height: f32,
}

/// What the shell should do on this launch.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct WindowPlan {
    /// Clamped normal placement. Always applied before maximizing so the
    /// window has sane restore bounds when the user un-maximizes.
    pub placement: Option<NormalPlacement>,
    pub maximized: bool,
}

impl WindowPlan {
    fn maximized_only() -> Self {
        Self {
            placement: None,
            maximized: true,
        }
    }
}

fn normalize_scale(scale: f32) -> f32 {
    if scale.is_finite() && (MIN_SCALE_FACTOR..=MAX_SCALE_FACTOR).contains(&scale) {
        scale
    } else {
        1.0
    }
}

/// Plan this launch's placement for a saved record. Window-system queries are
/// best-effort: when the monitor cannot be determined, maximize (always safe).
pub fn plan_restore(saved: Option<&SavedWindow>) -> WindowPlan {
    let query = saved
        .and_then(SavedWindow::outer_rect)
        .and_then(work_area_near)
        .or_else(primary_work_area);
    let Some((work, scale)) = query else {
        return WindowPlan::maximized_only();
    };
    plan_with_frame(saved, work, scale, frame_size_for_scale(scale))
}

/// Apply a plan to a Slint window before `show()`: normal bounds first, then
/// the maximize request. Nothing here waits for backend data.
pub fn apply_window_plan(window: &slint::Window, plan: &WindowPlan) {
    if let Some(placement) = plan.placement {
        window.set_position(slint::PhysicalPosition::new(placement.x, placement.y));
        window.set_size(slint::LogicalSize::new(
            placement.logical_width,
            placement.logical_height,
        ));
    }
    window.set_maximized(plan.maximized);
}

/// Pure placement policy, separated from the Win32 queries so every DPI and
/// work-area case is unit-testable.
///
/// `saved` is the persisted outer rectangle at its old scale. `work` is the
/// current target monitor's work area (physical pixels). `frame` is the
/// current non-client frame size (physical pixels).
pub fn plan_with_frame(
    saved: Option<&SavedWindow>,
    work: Rect,
    current_scale: f32,
    frame: FrameSize,
) -> WindowPlan {
    let scale = normalize_scale(current_scale);
    if !work.is_valid() {
        return WindowPlan::maximized_only();
    }

    let frame_width = frame.width.max(0);
    let frame_height = frame.height.max(0);
    let min_inner_width = MIN_LOGICAL_WIDTH * scale;
    let min_inner_height = MIN_LOGICAL_HEIGHT * scale;

    // A normal window cannot satisfy the shell's minimum size in this work
    // area (extreme DPI on a small screen): only maximized is reachable.
    if min_inner_width + frame_width as f32 > work.width as f32
        || min_inner_height + frame_height as f32 > work.height as f32
    {
        return WindowPlan::maximized_only();
    }

    let fallback = WindowPlan {
        placement: Some(centered_default_placement(work, scale, frame)),
        maximized: true,
    };

    let Some(saved) = saved.and_then(|record| record.normalized()) else {
        // First launch, or corrupt geometry: maximize, but still give the
        // window fitting restore bounds for a later un-maximize.
        return fallback;
    };

    let saved_scale = normalize_scale(saved.scale_factor);
    // Preserve the logical size the user chose, then convert to the current
    // monitor's scale. Saved dimensions include the non-client frame.
    let desired_inner_width = saved.width as f32 / saved_scale * scale - frame_width as f32;
    let desired_inner_height = saved.height as f32 / saved_scale * scale - frame_height as f32;
    let inner_width = desired_inner_width.max(min_inner_width);
    let inner_height = desired_inner_height.max(min_inner_height);
    let outer_width = (inner_width + frame_width as f32).round() as i32;
    let outer_height = (inner_height + frame_height as f32).round() as i32;

    // A saved window larger than the visible work area would hide its title
    // bar or resize edges. The safe fallback is maximized with default bounds.
    if outer_width > work.width || outer_height > work.height {
        return fallback;
    }

    let x = saved
        .x
        .clamp(work.x, work.right().saturating_sub(outer_width));
    let y = saved
        .y
        .clamp(work.y, work.bottom().saturating_sub(outer_height));

    WindowPlan {
        placement: Some(NormalPlacement {
            x,
            y,
            logical_width: inner_width / scale,
            logical_height: inner_height / scale,
        }),
        maximized: saved.maximized,
    }
}

fn centered_default_placement(work: Rect, scale: f32, frame: FrameSize) -> NormalPlacement {
    let frame_width = frame.width.max(0) as f32;
    let frame_height = frame.height.max(0) as f32;
    let min_outer_width = MIN_LOGICAL_WIDTH * scale + frame_width;
    let min_outer_height = MIN_LOGICAL_HEIGHT * scale + frame_height;
    let preferred_outer_width = PREFERRED_LOGICAL_WIDTH * scale + frame_width;
    let preferred_outer_height = PREFERRED_LOGICAL_HEIGHT * scale + frame_height;

    let outer_width = preferred_outer_width
        .min(work.width as f32 * DEFAULT_WORK_AREA_FRACTION)
        .max(min_outer_width)
        .min(work.width as f32)
        .round() as i32;
    let outer_height = preferred_outer_height
        .min(work.height as f32 * DEFAULT_WORK_AREA_FRACTION)
        .max(min_outer_height)
        .min(work.height as f32)
        .round() as i32;

    let x = work.x + (work.width - outer_width) / 2;
    let y = work.y + (work.height - outer_height) / 2;
    NormalPlacement {
        x,
        y,
        logical_width: (outer_width as f32 - frame_width).max(1.0) / scale,
        logical_height: (outer_height as f32 - frame_height).max(1.0) / scale,
    }
}

/// Capture the window's current state for persistence: the *normal* outer
/// rectangle (never the maximized rectangle) plus whether it is maximized.
/// Returns `None` when the window has no usable bounds yet.
pub fn capture_window_state(window: &slint::Window) -> Option<SavedWindow> {
    #[cfg(windows)]
    if let Some(saved) = win32::capture_placement(window) {
        return saved.normalized();
    }

    // Portable fallback: Slint reports the outer position and inner size.
    // Without a platform normal-rect query we only trust a non-maximized
    // window; a maximized window would otherwise persist maximized bounds.
    if window.is_maximized() {
        return None;
    }
    let scale = normalize_scale(window.scale_factor());
    let position = window.position();
    let size = window.size();
    if size.width == 0 || size.height == 0 {
        return None;
    }
    let frame = frame_size_for_scale(scale);
    SavedWindow {
        x: position.x,
        y: position.y,
        width: size.width as i32 + frame.width,
        height: size.height as i32 + frame.height,
        maximized: false,
        scale_factor: scale,
    }
    .normalized()
}

/// Make the process per-monitor DPI aware before any window or monitor query.
/// winit normally does this when the event loop is created, but startup
/// placement is planned earlier; without it, monitor/work-area/DPI queries are
/// virtualized to 96 DPI on scaled displays and the clamp uses the wrong space.
pub fn ensure_dpi_awareness() {
    #[cfg(windows)]
    {
        win32::set_dpi_awareness();
    }
}

fn work_area_near(rect: Rect) -> Option<(Rect, f32)> {
    #[cfg(windows)]
    {
        win32::query_work_area_near(rect)
    }
    #[cfg(not(windows))]
    {
        let _ = rect;
        None
    }
}

fn primary_work_area() -> Option<(Rect, f32)> {
    #[cfg(windows)]
    {
        win32::query_primary_work_area()
    }
    #[cfg(not(windows))]
    {
        None
    }
}

fn frame_size_for_scale(scale: f32) -> FrameSize {
    #[cfg(windows)]
    {
        win32::query_frame_size_for_scale(scale)
    }
    #[cfg(not(windows))]
    {
        let _ = scale;
        FrameSize::default()
    }
}

#[cfg(windows)]
mod win32 {
    use std::ffi::c_void;

    use raw_window_handle::{HasWindowHandle, RawWindowHandle};

    use super::{normalize_scale, FrameSize, Rect, SavedWindow};

    const MONITOR_DEFAULTTOPRIMARY: u32 = 1;
    const MONITOR_DEFAULTTONEAREST: u32 = 2;
    const MDT_EFFECTIVE_DPI: i32 = 0;
    /// `DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2` is the pseudo-handle -4.
    const PER_MONITOR_AWARE_V2: isize = -4;
    const SW_SHOWMAXIMIZED: u32 = 3;
    const WPF_RESTORETOMAXIMIZED: u32 = 0x0002;
    const WS_OVERLAPPEDWINDOW: u32 = 0x00CF_0000;
    const WS_CLIPSIBLINGS: u32 = 0x0200_0000;
    const WS_EX_WINDOWEDGE: u32 = 0x0000_0100;

    #[repr(C)]
    #[derive(Debug, Clone, Copy, Default)]
    #[allow(non_snake_case)]
    struct POINT {
        x: i32,
        y: i32,
    }

    #[repr(C)]
    #[derive(Debug, Clone, Copy, Default)]
    #[allow(non_snake_case)]
    struct RECT {
        left: i32,
        top: i32,
        right: i32,
        bottom: i32,
    }

    #[repr(C)]
    #[derive(Debug, Clone, Copy, Default)]
    #[allow(non_snake_case)]
    struct MONITORINFO {
        cbSize: u32,
        rcMonitor: RECT,
        rcWork: RECT,
        dwFlags: u32,
    }

    #[repr(C)]
    #[derive(Debug, Clone, Copy, Default)]
    #[allow(non_snake_case)]
    struct WINDOWPLACEMENT {
        length: u32,
        flags: u32,
        showCmd: u32,
        ptMinPosition: POINT,
        ptMaxPosition: POINT,
        rcNormalPosition: RECT,
    }

    #[link(name = "user32")]
    extern "system" {
        fn MonitorFromRect(lprc: *const RECT, dwFlags: u32) -> *mut c_void;
        fn MonitorFromPoint(pt: POINT, dwFlags: u32) -> *mut c_void;
        fn MonitorFromWindow(hwnd: *mut c_void, dwFlags: u32) -> *mut c_void;
        fn GetMonitorInfoW(hMonitor: *mut c_void, lpmi: *mut MONITORINFO) -> i32;
        fn GetWindowPlacement(hWnd: *mut c_void, lpwndpl: *mut WINDOWPLACEMENT) -> i32;
        fn IsZoomed(hWnd: *mut c_void) -> i32;
        fn GetDpiForSystem() -> u32;
        fn SetProcessDpiAwarenessContext(value: *mut c_void) -> i32;
        fn SetProcessDPIAware() -> i32;
        fn AdjustWindowRectExForDpi(
            lpRect: *mut RECT,
            dwStyle: u32,
            bMenu: i32,
            dwExStyle: u32,
            dpi: u32,
        ) -> i32;
        fn AdjustWindowRectEx(lpRect: *mut RECT, dwStyle: u32, bMenu: i32, dwExStyle: u32) -> i32;
    }

    #[link(name = "shcore")]
    extern "system" {
        fn GetDpiForMonitor(
            hmonitor: *mut c_void,
            dpiType: i32,
            dpiX: *mut u32,
            dpiY: *mut u32,
        ) -> i32;
    }

    /// Set per-monitor-v2 awareness once, before any window exists. When the
    /// process manifest or winit already set awareness, both calls are no-ops.
    pub fn set_dpi_awareness() {
        unsafe {
            if SetProcessDpiAwarenessContext(PER_MONITOR_AWARE_V2 as *mut c_void) == 0 {
                let _ = SetProcessDPIAware();
            }
        }
    }

    fn monitor_info(hmonitor: *mut c_void) -> Option<(Rect, f32)> {
        if hmonitor.is_null() {
            return None;
        }
        unsafe {
            let mut info = MONITORINFO {
                cbSize: std::mem::size_of::<MONITORINFO>() as u32,
                ..MONITORINFO::default()
            };
            if GetMonitorInfoW(hmonitor, &mut info) == 0 {
                return None;
            }
            let mut dpi_x = 0u32;
            let mut dpi_y = 0u32;
            let dpi = if GetDpiForMonitor(hmonitor, MDT_EFFECTIVE_DPI, &mut dpi_x, &mut dpi_y) == 0
                && dpi_x != 0
            {
                dpi_x as f32
            } else {
                let system_dpi = GetDpiForSystem();
                if system_dpi == 0 {
                    96.0
                } else {
                    system_dpi as f32
                }
            };
            let work = info.rcWork;
            Some((
                Rect {
                    x: work.left,
                    y: work.top,
                    width: work.right - work.left,
                    height: work.bottom - work.top,
                },
                dpi / 96.0,
            ))
        }
    }

    pub fn query_work_area_near(rect: Rect) -> Option<(Rect, f32)> {
        let native = RECT {
            left: rect.x,
            top: rect.y,
            right: rect.x.saturating_add(rect.width),
            bottom: rect.y.saturating_add(rect.height),
        };
        unsafe { monitor_info(MonitorFromRect(&native, MONITOR_DEFAULTTONEAREST)) }
    }

    pub fn query_primary_work_area() -> Option<(Rect, f32)> {
        unsafe {
            monitor_info(MonitorFromPoint(
                POINT { x: 0, y: 0 },
                MONITOR_DEFAULTTOPRIMARY,
            ))
        }
    }

    fn monitor_scale_for_window(hwnd: *mut c_void) -> Option<f32> {
        unsafe {
            let monitor = MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST);
            monitor_info(monitor).map(|(_, scale)| scale)
        }
    }

    /// Non-client frame size for winit's decorated, resizable window style at
    /// the given DPI scale. Physical pixels.
    pub fn query_frame_size_for_scale(scale: f32) -> FrameSize {
        let scale = normalize_scale(scale);
        let dpi = (96.0 * scale).round().max(96.0) as u32;
        let style = WS_OVERLAPPEDWINDOW | WS_CLIPSIBLINGS;
        unsafe {
            let mut rect = RECT::default();
            if AdjustWindowRectExForDpi(&mut rect, style, 0, WS_EX_WINDOWEDGE, dpi) != 0 {
                return FrameSize {
                    width: (rect.right - rect.left).max(0),
                    height: (rect.bottom - rect.top).max(0),
                };
            }
            let mut rect = RECT::default();
            if AdjustWindowRectEx(&mut rect, style, 0, WS_EX_WINDOWEDGE) != 0 {
                return FrameSize {
                    width: ((rect.right - rect.left) as f32 * scale).round() as i32,
                    height: ((rect.bottom - rect.top) as f32 * scale).round() as i32,
                };
            }
        }
        // Last-resort conservative frame, still scaled by DPI.
        FrameSize {
            width: (16.0 * scale).round() as i32,
            height: (39.0 * scale).round() as i32,
        }
    }

    fn window_hwnd(window: &slint::Window) -> Option<*mut c_void> {
        let handle = window.window_handle();
        match handle.window_handle().ok()?.as_raw() {
            RawWindowHandle::Win32(handle) => Some(handle.hwnd.get() as *mut c_void),
            _ => None,
        }
    }

    /// Read the normal placement directly from the OS: `rcNormalPosition` is
    /// the restore rectangle even while the window is maximized or minimized.
    pub fn capture_placement(window: &slint::Window) -> Option<SavedWindow> {
        let hwnd = window_hwnd(window)?;
        unsafe {
            let mut placement = WINDOWPLACEMENT {
                length: std::mem::size_of::<WINDOWPLACEMENT>() as u32,
                ..WINDOWPLACEMENT::default()
            };
            if GetWindowPlacement(hwnd, &mut placement) == 0 {
                return None;
            }
            let normal = placement.rcNormalPosition;
            let width = normal.right - normal.left;
            let height = normal.bottom - normal.top;
            if width <= 0 || height <= 0 {
                return None;
            }
            let maximized = placement.showCmd == SW_SHOWMAXIMIZED
                || (placement.flags & WPF_RESTORETOMAXIMIZED) != 0
                || IsZoomed(hwnd) != 0;
            let scale = monitor_scale_for_window(hwnd)
                .unwrap_or_else(|| normalize_scale(window.scale_factor()));
            Some(SavedWindow {
                x: normal.left,
                y: normal.top,
                width,
                height,
                maximized,
                scale_factor: scale,
            })
        }
    }
}
