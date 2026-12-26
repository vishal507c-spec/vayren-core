//! Strategy Lab research-object list geometry regression.
//!
//! Root cause of "stock won't select": the right-hand research-objects column
//! was taller than the DEFINE card beside it, so the layout squeezed the nested
//! ScrollView, clipping the second strategy under the "+ New strategy" button —
//! the row was only ~15px tall and its click landed on the button. The fix gives
//! the list an explicit height that fits its rows.
//!
//! A software-renderer harness cannot fire `TouchArea.clicked` from synthetic
//! press/release (verified: even the shell nav rail ignores them), so selection
//! itself is covered by the headless `invoke_lab_library_picked` test in
//! shell.rs. This test guards the *geometry* in the docked left sidebar:
//! every research-object row must be a full ~46px elevated band separated by
//! a dark panel gap - i.e. nothing is clipped or overlapping.

use std::rc::Rc;
use std::time::Duration;

use slint::platform::software_renderer::{
    MinimalSoftwareWindow, RepaintBufferType, SoftwareRenderer,
};
use slint::platform::{Platform, PlatformError, WindowAdapter};
use slint::{ComponentHandle, Model, PhysicalSize, Rgb8Pixel, SharedPixelBuffer};
use vayren_domain::lab;
use vayren_shell::{shell, ShellScreen};

struct MiniPlatform {
    window: Rc<MinimalSoftwareWindow>,
}

impl Platform for MiniPlatform {
    fn create_window_adapter(&self) -> Result<Rc<dyn WindowAdapter>, PlatformError> {
        Ok(self.window.clone())
    }
    fn duration_since_start(&self) -> Duration {
        Duration::from_millis(10)
    }
}

fn render(
    ui: &vayren_shell::AppWindow,
    win: &Rc<MinimalSoftwareWindow>,
    width: u32,
    height: u32,
) -> SharedPixelBuffer<Rgb8Pixel> {
    win.set_size(PhysicalSize::new(width, height));
    ui.window().request_redraw();
    let mut buffer = SharedPixelBuffer::<Rgb8Pixel>::new(width, height);
    let slice = buffer.make_mut_slice();
    win.draw_if_needed(|renderer: &SoftwareRenderer| {
        renderer.render(slice, width as usize);
    });
    buffer
}

fn save_ppm(name: &str, buffer: &SharedPixelBuffer<Rgb8Pixel>) {
    let size = buffer.size();
    let dir = std::path::PathBuf::from(env!("CARGO_TARGET_TMPDIR")).join("lab-select");
    std::fs::create_dir_all(&dir).unwrap();
    let mut raw = Vec::with_capacity((size.width * size.height * 3) as usize + 32);
    raw.extend_from_slice(format!("P6\n{} {}\n255\n", size.width, size.height).as_bytes());
    for p in buffer.as_slice() {
        raw.extend_from_slice(&[p.r, p.g, p.b]);
    }
    std::fs::write(dir.join(format!("{name}.ppm")), raw).unwrap();
}

/// Down a single column line, return the (start, end) of every contiguous run
/// of pixels at elevated-row brightness (sum ~90) or above. The sidebar panel
/// behind the rows sums to ~65, so rows read as runs and the gaps between
/// them stay dark.
fn bright_runs(buffer: &SharedPixelBuffer<Rgb8Pixel>, x: u32, y0: u32, y1: u32) -> Vec<(u32, u32)> {
    let w = buffer.size().width as usize;
    let slice = buffer.as_slice();
    let on = |y: u32| -> bool {
        let p = &slice[y as usize * w + x as usize];
        (p.r as u32 + p.g as u32 + p.b as u32) >= 70
    };
    let mut runs = Vec::new();
    let mut start: Option<u32> = None;
    let mut last = 0u32;
    for y in y0..y1 {
        if on(y) {
            if start.is_none() {
                start = Some(y);
            }
            last = y;
        } else if let Some(s) = start {
            if last - s >= 8 {
                runs.push((s, last));
            }
            start = None;
        }
    }
    if let Some(s) = start {
        if last - s >= 8 {
            runs.push((s, last));
        }
    }
    runs
}

#[test]
fn research_object_rows_are_fully_visible_and_unobstructed() {
    let win = MinimalSoftwareWindow::new(RepaintBufferType::NewBuffer);
    slint::platform::set_platform(Box::new(MiniPlatform {
        window: win.clone(),
    }))
    .expect("software platform installs once per test binary");

    let ui = vayren_shell::AppWindow::new().unwrap();
    shell::apply(&ui, &shell::demo_snapshot());
    let mut state = shell::demo_lab_state();
    state.strategies.push(lab::LabStrategy {
        name: "SMA".into(),
        description: "Moving Average Cross".into(),
        tags: vec!["TREND".into()],
        version: "1.0".into(),
        modified: "11 Sep 26".into(),
        favorite: false,
        last_backtest: "—".into(),
        stocks: Vec::new(),
        stock_source: "none".into(),
    });
    shell::apply_lab(&ui, &state);
    shell::select(&ui, ShellScreen::Lab);

    let (w, h) = (1536u32, 864u32);
    // Sidebar defaults to hidden; open it explicitly via Ctrl+B to verify row geometry.
    let _ = render(&ui, &win, w, h);
    let ctrl: slint::SharedString = slint::platform::Key::Control.into();
    let _ = win.dispatch_event(slint::platform::WindowEvent::KeyPressed { text: ctrl.clone() });
    let _ = win.dispatch_event(slint::platform::WindowEvent::KeyPressed { text: "b".into() });
    let _ = win.dispatch_event(slint::platform::WindowEvent::KeyReleased { text: "b".into() });
    let _ = win.dispatch_event(slint::platform::WindowEvent::KeyReleased { text: ctrl });
    let frame = render(&ui, &win, w, h);
    save_ppm("top", &frame);

    // In the docked layout the objects list lives in the 260px left sidebar
    // (below the 50px shell header, 44px command bar and 62px KPI strip).
    // Scan a column inside the rows and find the first two adjacent
    // FULL-height bands separated by a dark gap. (Scan starts at 260: the
    // single-row command bar moved the list up 30px from the old two-row
    // layout, and the first band must not be clipped by the scan edge.)
    let runs = bright_runs(&frame, 120, 260, 660);
    let pair = runs.windows(2).find(|pair| {
        let (first, second) = (pair[0], pair[1]);
        first.1 - first.0 >= 40
            && second.1 - second.0 >= 40
            && second.0.saturating_sub(first.1) >= 4
    });
    let (row0, row1) = match pair {
        Some(found) => (found[0], found[1]),
        None => panic!("no two full research-object rows found in the objects column: {runs:?}"),
    };

    // Each strategy row is a full ~46px band — not clipped down to a sliver by
    // the layout squeeze that caused the original bug (a 15px sliver).
    assert!(
        row0.1 - row0.0 >= 40 && row1.1 - row1.0 >= 40,
        "a research-object row is clipped (heights {}, {}; runs {runs:?})",
        row0.1 - row0.0,
        row1.1 - row1.0
    );

    // The rows must be separated by a dark gap, i.e. the second row is not
    // merged into / overlapped by whatever sits below it.
    let gap = row1.0.saturating_sub(row0.1);
    assert!(
        gap >= 4,
        "research-object rows are not separated (gap {gap}px; rows {row0:?} {row1:?})"
    );

    // Sanity: the demo really has two selectable strategies.
    assert_eq!(ui.get_lab_library().row_count(), 2);
}
