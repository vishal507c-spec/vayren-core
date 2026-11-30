//! Real off-screen pixel render & Slint contract verification for SYSTEM → BROKERS,
//! EC2 GATEWAY panel, and separated Connection vs Trading Readiness states.
//!
//! Renders `AppWindow` with `MinimalSoftwareWindow` + `SoftwareRenderer` at normal
//! (`1280x800`) and compact (`1024x640`) viewports across gateway online/offline,
//! restart active/succeeded, code checking/unknown/updated/not-updated, and FYERS
//! verifying/connected/offline states, saving BMP snapshots for visual audit.

use serde_json::json;
use slint::platform::software_renderer::{MinimalSoftwareWindow, RepaintBufferType};
use slint::platform::{Platform, PlatformError, WindowAdapter};
use slint::{ComponentHandle, LogicalSize, Model, Rgb8Pixel};
use std::rc::Rc;
use std::time::Duration;
use vayren_domain::broker_connection::{connection_state, progress_steps, ConnectionState};
use vayren_shell::{
    live, remote_live, shell, AppWindow, BrokerRowView, CredentialFieldView, ProgressStepView,
    ShellScreen,
};

struct SystemRenderPlatform {
    window: Rc<MinimalSoftwareWindow>,
}

impl Platform for SystemRenderPlatform {
    fn create_window_adapter(&self) -> Result<Rc<dyn WindowAdapter>, PlatformError> {
        Ok(self.window.clone())
    }

    fn duration_since_start(&self) -> Duration {
        Duration::from_millis(16)
    }
}

fn save_bmp(path: &std::path::Path, pixels: &[Rgb8Pixel], width: u32, height: u32) {
    let stride = ((width * 3 + 3) / 4) * 4;
    let mut data = vec![0u8; (stride * height) as usize];
    for y in 0..height {
        for x in 0..width {
            let p = &pixels[(y * width + x) as usize];
            let out = ((height - 1 - y) * stride + x * 3) as usize;
            data[out] = p.b;
            data[out + 1] = p.g;
            data[out + 2] = p.r;
        }
    }
    let file_size = 54 + data.len() as u32;
    let mut header = vec![0u8; 54];
    header[0] = b'B';
    header[1] = b'M';
    header[2..6].copy_from_slice(&file_size.to_le_bytes());
    header[10] = 54;
    header[14] = 40;
    header[18..22].copy_from_slice(&width.to_le_bytes());
    header[22..26].copy_from_slice(&height.to_le_bytes());
    header[26] = 1;
    header[28] = 24;
    let mut file = std::fs::File::create(path).unwrap();
    use std::io::Write;
    file.write_all(&header).unwrap();
    file.write_all(&data).unwrap();
}

struct ColorCounts {
    green: usize,
    amber: usize,
    red: usize,
    text: usize,
}

fn count_colors(pixels: &[Rgb8Pixel]) -> ColorCounts {
    let mut c = ColorCounts {
        green: 0,
        amber: 0,
        red: 0,
        text: 0,
    };
    for px in pixels {
        let (r, g, b) = (px.r, px.g, px.b);
        if r.abs_diff(33) <= 28 && g.abs_diff(197) <= 28 && b.abs_diff(139) <= 28 {
            c.green += 1;
        }
        // VayrenPalette.amber (#DDAA45 = 221, 170, 69) or warm warn-dim (#4A3C18)
        if (r.abs_diff(221) <= 28 && g.abs_diff(170) <= 28 && b.abs_diff(69) <= 28)
            || (r.abs_diff(74) <= 12 && g.abs_diff(60) <= 12 && b.abs_diff(24) <= 12)
        {
            c.amber += 1;
        }
        if r.abs_diff(240) <= 28 && g.abs_diff(90) <= 28 && b.abs_diff(103) <= 28 {
            c.red += 1;
        }
        if (r.abs_diff(230) <= 28 && g.abs_diff(237) <= 28 && b.abs_diff(243) <= 28)
            || (r.abs_diff(139) <= 20 && g.abs_diff(152) <= 20 && b.abs_diff(167) <= 20)
        {
            c.text += 1;
        }
    }
    c
}

fn render_to(
    ui: &AppWindow,
    win: &Rc<MinimalSoftwareWindow>,
    dir: &std::path::Path,
    name: &str,
    width: u32,
    height: u32,
) -> ColorCounts {
    win.set_size(LogicalSize::new(width as f32, height as f32));
    ui.window().request_redraw();
    slint::platform::update_timers_and_animations();
    let mut buffer = vec![Rgb8Pixel::default(); (width * height) as usize];
    let mut painted = false;
    win.draw_if_needed(|renderer| {
        renderer.render(&mut buffer, width as usize);
        painted = true;
    });
    assert!(painted, "Slint failed to paint {name} ({width}x{height})");
    let path = dir.join(format!("{name}_{width}x{height}.bmp"));
    save_bmp(&path, &buffer, width, height);
    println!("rendered {}", path.display());
    let counts = count_colors(&buffer);
    assert!(counts.text > 150, "{name}: rendered almost no text");
    counts
}

fn populate_system_fyers(ui: &AppWindow, session_state: &str, reason: &str) {
    let sections = json!({
        "broker_session": {
            "broker_id": "fyers",
            "state": session_state,
            "reason": reason,
            "account_id": if session_state == "CONNECTED" { "XV29244" } else { "" },
            "configured": true,
        },
        "brokers": [
            {
                "id": "zerodha",
                "display_name": "Zerodha",
                "venue_subtitle": "Kite Connect v3",
                "configured": false,
                "connected": false,
            },
            {
                "id": "fyers",
                "display_name": "Fyers",
                "venue_subtitle": "FYERS API v3",
                "configured": true,
                "connected": session_state == "CONNECTED",
            }
        ]
    });
    let auth = remote_live::BrokerAuthority {
        broker_id: "fyers".to_string(),
        display_name: "Fyers".to_string(),
        session: sections["broker_session"].clone(),
        field_keys: vec![
            "app_id".into(),
            "secret".into(),
            "client_id".into(),
            "totp_secret".into(),
            "pin".into(),
            "redirect_uri".into(),
        ],
        field_labels: vec![
            "App ID".into(),
            "Secret".into(),
            "Client ID".into(),
            "TOTP Secret".into(),
            "PIN".into(),
            "Redirect URI".into(),
        ],
        field_secret: vec![false, true, false, true, true, false],
        field_required: vec![true, true, false, false, false, false],
        fields_configured: true,
    };
    let verdict = remote_live::session_verdict(&auth);
    let cstate = connection_state(session_state, true);
    ui.set_conn_broker_id("fyers".into());
    ui.set_conn_default_id("fyers".into());
    ui.set_conn_display_name("Fyers".into());
    ui.set_conn_venue_subtitle("FYERS API v3".into());
    ui.set_conn_env_label("EC2 LIVE".into());
    ui.set_conn_session_origin("EC2 gateway · authoritative session".into());
    ui.set_conn_pill_label(verdict.pill_label.clone().into());
    ui.set_conn_pill_tone(verdict.pill_tone);
    ui.set_conn_is_connected(verdict.connected);
    ui.set_conn_is_degraded(verdict.is_degraded);
    ui.set_conn_is_failed(verdict.failed);
    ui.set_conn_status_message(verdict.status_message.clone().into());
    ui.set_conn_description(verdict.description.clone().into());
    ui.set_conn_form_enabled(!verdict.in_progress);
    ui.set_conn_cta_enabled(!verdict.in_progress);
    ui.set_conn_cta_label(if verdict.connected {
        "Manage Connection".into()
    } else {
        "Connect to Fyers".into()
    });
    ui.set_conn_disconnect_visible(verdict.connected);
    ui.set_conn_disconnect_enabled(verdict.connected);
    ui.set_conn_saved_sentinel(shell::SAVED_CREDENTIAL_SENTINEL.into());
    ui.set_broker_field_v0(shell::SAVED_CREDENTIAL_SENTINEL.into());
    ui.set_broker_field_v1(shell::SAVED_CREDENTIAL_SENTINEL.into());
    ui.set_broker_field_v2(shell::SAVED_CREDENTIAL_SENTINEL.into());
    ui.set_broker_field_v3(shell::SAVED_CREDENTIAL_SENTINEL.into());
    ui.set_broker_field_v4(shell::SAVED_CREDENTIAL_SENTINEL.into());
    ui.set_broker_field_v5(shell::SAVED_CREDENTIAL_SENTINEL.into());
    ui.set_conn_fields(
        Rc::new(slint::VecModel::from(
            auth.field_keys
                .iter()
                .enumerate()
                .map(|(i, k)| CredentialFieldView {
                    key: k.clone().into(),
                    label: auth.field_labels[i].clone().into(),
                    placeholder: "".into(),
                    secret: auth.field_secret[i],
                    required: auth.field_required[i],
                    saved: true,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_conn_progress(
        Rc::new(slint::VecModel::from(
            progress_steps(cstate)
                .into_iter()
                .map(|s| ProgressStepView {
                    index: s.index,
                    title: s.title.into(),
                    subtitle: s.subtitle.into(),
                    state: s.state,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_conn_brokers(
        Rc::new(slint::VecModel::from(vec![
            BrokerRowView {
                id: "zerodha".into(),
                display_name: "Zerodha".into(),
                mark: "Z".into(),
                venue_subtitle: "Kite Connect v3".into(),
                status_label: "Not Connected".into(),
                status_tone: 0,
                selected: false,
                connected: false,
            },
            BrokerRowView {
                id: "fyers".into(),
                display_name: "Fyers".into(),
                mark: "F".into(),
                venue_subtitle: "FYERS API v3".into(),
                status_label: verdict.pill_label.into(),
                status_tone: verdict.pill_tone,
                selected: true,
                connected: verdict.connected,
            },
        ]))
        .into(),
    );
}

#[test]
fn system_and_live_status_contracts_no_hardcoded_lies() {
    let app_src = include_str!("../ui/app.slint");
    let conn_src = include_str!("../ui/broker_connection.slint");
    assert!(
        !app_src.contains("41%") && !conn_src.contains("41%") && !conn_src.contains("27d"),
        "Hardcoded EC2 metrics must never appear in Slint UI defaults"
    );
    assert!(
        !conn_src.contains("Live trading ready"),
        "Broker connected banner must never falsely claim live trading readiness"
    );
    assert!(
        app_src.contains("server-code-status: \"SERVER CODE: UNKNOWN\"")
            && app_src.contains("server-status: \"DISCONNECTED\""),
        "Startup Slint defaults must be honest DISCONNECTED / UNKNOWN"
    );
}

#[test]
fn render_system_and_live_states_and_capture_visuals() {
    let window = MinimalSoftwareWindow::new(RepaintBufferType::NewBuffer);
    slint::platform::set_platform(Box::new(SystemRenderPlatform {
        window: window.clone(),
    }))
    .expect("software platform");

    let out = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("..")
        .join("..")
        .join("target")
        .join("render-system");
    std::fs::create_dir_all(&out).unwrap();

    let ui = AppWindow::new().unwrap();
    shell::select(&ui, ShellScreen::Broker);

    // 1. Gateway CONNECTED + Worker STOPPED (neutral!) + Code CHECKING (amber) + FYERS VERIFYING (Step 4 active)
    ui.set_server_host_label("ip-172-31-12-198".into());
    ui.set_server_status("CONNECTED".into());
    ui.set_server_status_tone(1);
    ui.set_worker_status("STOPPED".into());
    ui.set_worker_status_tone(0);
    ui.set_server_code_status("SERVER CODE: CHECKING".into());
    ui.set_server_metrics("RAM: 35% · Disk: 85% · Up: 75d 8h".into());
    ui.set_server_op_busy(true);
    ui.set_server_restart_active(true);
    ui.set_server_op_tone(2);
    ui.set_server_op_feedback("● Reconnected — verifying gateway + worker health…".into());
    populate_system_fyers(&ui, "VERIFYING", "verifying account…");
    let step4_active = ui.get_conn_progress().row_data(3).unwrap();
    assert_eq!(step4_active.state, 1, "VERIFYING must activate Step 4");
    let c1 = render_to(&ui, &window, &out, "system_verifying_restarting", 1280, 800);
    assert!(
        c1.amber > 50,
        "Restart/CHECKING/VERIFYING must show amber visuals"
    );

    // 2. Compact viewport (1024x640) - Connected cleanly, Restart Complete
    ui.set_server_op_busy(false);
    ui.set_server_restart_active(false);
    ui.set_server_op_tone(1);
    ui.set_server_op_feedback(
        "✓ Gateway restarted (PID 1327010) · Worker STOPPED · Code UPDATED".into(),
    );
    ui.set_server_code_status("SERVER CODE: UPDATED".into());
    populate_system_fyers(&ui, "CONNECTED", "all checks passed");
    let c2 = render_to(&ui, &window, &out, "system_connected_compact", 1024, 640);
    assert!(c2.green > 100);

    // 3. Gateway OFFLINE -> Server Code UNKNOWN (neutral, NOT NOT UPDATED!), Broker Gateway Offline (red)
    ui.set_server_status("OFFLINE".into());
    ui.set_server_status_tone(3);
    ui.set_worker_status("UNKNOWN".into());
    ui.set_worker_status_tone(0);
    ui.set_server_code_status("SERVER CODE: UNKNOWN".into());
    ui.set_server_op_tone(3);
    ui.set_server_op_feedback("✕ Restart timed out while reconnecting to EC2 gateway.".into());
    ui.set_conn_pill_label("Gateway Offline".into());
    ui.set_conn_pill_tone(3);
    ui.set_conn_is_connected(false);
    ui.set_conn_is_failed(false);
    ui.set_conn_cta_enabled(false);
    ui.set_conn_cta_label("Gateway Offline".into());
    ui.set_conn_cta_arrow(false);
    ui.set_conn_disconnect_visible(false);
    ui.set_conn_description(
        "EC2 gateway offline — broker session unverified until reconnect.".into(),
    );
    ui.set_conn_status_message(
        "EC2 gateway offline — broker session unverified until reconnect.".into(),
    );
    ui.set_conn_progress(
        Rc::new(slint::VecModel::from(
            progress_steps(ConnectionState::Ready)
                .into_iter()
                .map(|s| ProgressStepView {
                    index: s.index,
                    title: s.title.into(),
                    subtitle: s.subtitle.into(),
                    state: s.state,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_conn_brokers(
        Rc::new(slint::VecModel::from(vec![
            BrokerRowView {
                id: "zerodha".into(),
                display_name: "Zerodha".into(),
                mark: "Z".into(),
                venue_subtitle: "Kite Connect v3".into(),
                status_label: "Not Connected".into(),
                status_tone: 0,
                selected: false,
                connected: false,
            },
            BrokerRowView {
                id: "fyers".into(),
                display_name: "Fyers".into(),
                mark: "F".into(),
                venue_subtitle: "FYERS API v3".into(),
                status_label: "Gateway Offline".into(),
                status_tone: 3,
                selected: true,
                connected: false,
            },
        ]))
        .into(),
    );
    let c3 = render_to(&ui, &window, &out, "system_gateway_offline", 1280, 800);
    assert!(c3.red > 50);

    // 4. LIVE screen showing separated Gateway CONNECTED / FYERS CONNECTED / Strategy BLOCKED
    let mut ls = live::LiveState::default();
    remote_live::apply_role(&mut ls, "trade");
    let live_snap = json!({
        "broker_session": {
            "broker_id": "fyers",
            "state": "CONNECTED",
            "auth_valid": true,
            "account_id": "XV29244",
            "reason": "all checks passed",
        },
        "broker": {"status": "CONNECTED", "name": "fyers", "connected": true, "account_id": "XV29244"},
        "strategy": {"status": "BLOCKED", "mode": "LIVE", "selected": "OBR", "running": false,
            "reason": "live confirmation required (explicit operator consent)"},
        "worker": {"status": "STOPPED", "running": false},
        "risk": {"status": "READY", "capital_source": "broker"},
        "capital": {"available": 250000.0, "effective": 250000.0, "max_risk": 5000.0, "broker_capital": 250000.0, "capital_source": "broker"},
        "reconciliation": {"status": "SYNCED", "blocks_live": false},
        "server_code": {"status": "SERVER CODE: UPDATED", "state": "UPDATED", "updated": true},
        "blockers": ["live confirmation required (explicit operator consent)"],
        "gates": [
            {"name": "BROKER_ADAPTER_READY", "passed": true, "reason": "ok"},
            {"name": "CREDENTIALS_READY", "passed": true, "reason": "ok"},
            {"name": "ACCOUNT_CONFIRMED", "passed": true, "reason": "XV29244"},
            {"name": "RISK_CONFIGURATION_VALID", "passed": true, "reason": "ok"},
            {"name": "EXECUTION_SAFETY_ENABLED", "passed": true, "reason": "ok"}
        ],
        "positions": [], "orders": [], "fills": [], "events": []
    });
    remote_live::apply_remote_snapshot_outcome(&mut ls, &live_snap, false, false, None);
    ls.gateway.status = "CONNECTED".to_string();
    ls.gateway.connected = true;
    shell::apply_live(&ui, &ls);
    shell::select(&ui, ShellScreen::Live);
    let c4 = render_to(&ui, &window, &out, "live_separated_readiness", 1280, 800);
    assert!(c4.green > 50 && c4.red > 50);
}
