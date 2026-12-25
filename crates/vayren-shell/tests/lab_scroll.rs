//! Strategy Lab zero-page-scroll verification (software renderer, off-screen).
//!
//! The docked workstation has NO outer page ScrollView: wheel events over
//! neutral chrome (the workspace tab strip) must leave the frame untouched,
//! while an internal surface (here the split-code TextEdit, driven through
//! the same PointerScrolled dispatch a native ScrollView consumes) scrolls
//! its own content and saturates at the document end. Pixels are the proof.
//!
//! Note: the virtual tables' custom TouchArea `scroll-event` handlers are
//! not reachable through this headless dispatch (the window model only
//! forwards wheel events to scrollable widgets); their band geometry is
//! pinned separately by `lab_rank_scroll_fast` and the domain window tests.

use std::rc::Rc;
use std::time::Duration;

use slint::platform::software_renderer::{
    MinimalSoftwareWindow, RepaintBufferType, SoftwareRenderer,
};
use slint::platform::{Platform, PlatformError, WindowAdapter, WindowEvent};
use slint::{ComponentHandle, LogicalPosition, PhysicalSize, Rgb8Pixel, SharedPixelBuffer};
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

fn pixel(buffer: &SharedPixelBuffer<Rgb8Pixel>, x: u32, y: u32) -> [u8; 3] {
    let p = &buffer.as_slice()[y as usize * buffer.size().width as usize + x as usize];
    [p.r, p.g, p.b]
}

fn differing_pixels(a: &SharedPixelBuffer<Rgb8Pixel>, b: &SharedPixelBuffer<Rgb8Pixel>) -> usize {
    a.as_slice()
        .iter()
        .zip(b.as_slice())
        .filter(|(x, y)| x.r.abs_diff(y.r) > 2 || x.g.abs_diff(y.g) > 2 || x.b.abs_diff(y.b) > 2)
        .count()
}

fn save_ppm(name: &str, buffer: &SharedPixelBuffer<Rgb8Pixel>) {
    let size = buffer.size();
    let dir = std::path::PathBuf::from(env!("CARGO_TARGET_TMPDIR")).join("lab-scroll");
    std::fs::create_dir_all(&dir).unwrap();
    let mut raw = Vec::with_capacity((size.width * size.height * 3) as usize + 32);
    raw.extend_from_slice(format!("P6\n{} {}\n255\n", size.width, size.height).as_bytes());
    for p in buffer.as_slice() {
        raw.extend_from_slice(&[p.r, p.g, p.b]);
    }
    std::fs::write(dir.join(format!("{name}.ppm")), raw).unwrap();
}

fn wheel(win: &Rc<MinimalSoftwareWindow>, at: LogicalPosition, delta_y: f32) {
    let _ = win.dispatch_event(WindowEvent::PointerMoved { position: at });
    let _ = win.dispatch_event(WindowEvent::PointerScrolled {
        position: at,
        delta_x: 0.0,
        delta_y,
    });
}

#[test]
fn lab_has_no_page_scroll_and_internal_editor_scrolls() {
    let win = MinimalSoftwareWindow::new(RepaintBufferType::NewBuffer);
    slint::platform::set_platform(Box::new(MiniPlatform {
        window: win.clone(),
    }))
    .expect("software platform installs once per test binary");

    let ui = vayren_shell::AppWindow::new().unwrap();
    shell::apply(&ui, &shell::demo_snapshot());
    // A long strategy source so the docked code editor actually scrolls.
    let mut state = shell::visual_fixture("complete");
    state.code = (0..200).map(|i| format!("value_{i} = {i}\n")).collect();
    shell::apply_lab(&ui, &state);
    shell::select(&ui, ShellScreen::Lab);

    let (w, h) = (1280u32, 720u32);
    // Warm-up frame: the first draw reports viewport heights and the Rust
    // bands settle to them; capture only steady-state frames.
    let _ = render(&ui, &win, w, h);
    let top = render(&ui, &win, w, h);
    save_ppm("top", &top);

    // Docked palette: the command bar surface is lab-panel.
    let panel = [15u8, 21, 29];
    let p = pixel(&top, 5, 55);
    assert!(
        p[0].abs_diff(panel[0]) <= 3
            && p[1].abs_diff(panel[1]) <= 3
            && p[2].abs_diff(panel[2]) <= 3,
        "command bar pixel {p:?} is not the docked panel surface"
    );

    // 1) Zero page scroll: wheel over the workspace tab strip (neutral
    //    chrome, no internal scroller beneath it) moves nothing at all.
    //    With the old page ScrollView this scrolled the whole document.
    let neutral = LogicalPosition::new(780.0, 174.0);
    wheel(&win, neutral, -240.0);
    wheel(&win, neutral, 240.0);
    let after_neutral = render(&ui, &win, w, h);
    let neutral_diff = differing_pixels(&top, &after_neutral);
    assert!(
        neutral_diff < 200,
        "wheel over neutral chrome scrolled the page: {neutral_diff} px differ"
    );

    // 2) Split Code starts hidden; clicking the CommandBar "Split code" button
    //    opens the right-docked editor pane (large visual diff on the frame).
    let at = LogicalPosition::new(1100.0, 350.0);
    let split_btn = LogicalPosition::new(1070.0, 72.0);
    let _ = win.dispatch_event(WindowEvent::PointerMoved {
        position: split_btn,
    });
    let _ = win.dispatch_event(WindowEvent::PointerPressed {
        position: split_btn,
        button: slint::platform::PointerEventButton::Left,
    });
    let _ = win.dispatch_event(WindowEvent::PointerReleased {
        position: split_btn,
        button: slint::platform::PointerEventButton::Left,
    });
    let _ = render(&ui, &win, w, h);
    let open_top = render(&ui, &win, w, h);
    let opened = differing_pixels(&top, &open_top);
    assert!(
        opened > 10_000,
        "Split code click should open the editor pane, only {opened} px differed"
    );

    // 3) Internal scroll: wheel over the split-code editor scrolls the
    //    editor's own document, not the page.
    wheel(&win, at, -240.0);
    let probe = render(&ui, &win, w, h);
    let down = if differing_pixels(&open_top, &probe) > 0 {
        -240.0
    } else {
        240.0
    };

    for _ in 0..40 {
        wheel(&win, at, down);
    }
    let bottom = render(&ui, &win, w, h);
    save_ppm("bottom", &bottom);
    let moved = differing_pixels(&open_top, &bottom);
    assert!(
        moved > 4000,
        "editor content barely moved: {moved} differing pixels (neutral floor {neutral_diff})"
    );

    // Past the document end the editor saturates - more wheel does nothing.
    for _ in 0..10 {
        wheel(&win, at, down);
    }
    let saturated = render(&ui, &win, w, h);
    assert!(
        differing_pixels(&bottom, &saturated) < 200,
        "editor bottom is not a scroll limit"
    );

    // Back to the top: the original frame must return.
    for _ in 0..80 {
        wheel(&win, at, -down);
    }
    let back = render(&ui, &win, w, h);
    save_ppm("back", &back);
    let residue = differing_pixels(&open_top, &back);
    assert!(
        residue * 200 < (w * h) as usize,
        "upward editor scroll did not restore the top: {residue} px differ"
    );
}
