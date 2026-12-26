//! VAYREN native UI binary — Rust + Slint application shell with Python backend.
//!
//! Production entry point: spawns headless Python backend, communicates via
//! JSON/IPC, renders native Slint UI. No legacy toolkit dependency.

// GUI subsystem on Windows: no console window ever — the app opens directly.
// Backend diagnostics stay available via the Slint status surfaces; startup
// failures surface as native UI messages, never as a terminal.
#![cfg_attr(target_os = "windows", windows_subsystem = "windows")]

use slint::ComponentHandle;
use std::cell::RefCell;
use std::rc::Rc;
use std::sync::{
    atomic::{AtomicBool, AtomicU64, Ordering},
    mpsc, Arc, Mutex,
};
use std::time::{Duration, Instant};

/// A control command that emits no progress for this long is a gateway
/// problem, not a slow but healthy venue call. Progress frames reset the
/// deadline, so a long broker authentication is reported honestly instead of
/// being mislabelled "gateway did not respond" after a fixed 8 seconds.
const COMMAND_DEADLINE: Duration = Duration::from_secs(20);

/// Broker-session command deadline, shared by every SYSTEM button binding.
/// `None` means no broker command is in flight. Progress frames keep pushing
/// it forward; the authoritative ack clears it (never a stale UI state).
static BROKER_PENDING: Mutex<Option<Instant>> = Mutex::new(None);

fn action_is_broker_command(action: &str) -> bool {
    matches!(
        action,
        "connect_broker"
            | "disconnect_broker"
            | "safe_disconnect"
            | "revoke_session"
            | "save_broker_credentials"
            | "broker_status"
    )
}
use vayren_shell::broker_connection::{BrokerWorkspace, ConnectionState};
use vayren_shell::lab;
use vayren_shell::live;
use vayren_shell::market;
use vayren_shell::market_download;
use vayren_shell::portfolio;
use vayren_shell::python_bridge::{BackendCommand, BackendResponse, BridgeResult, PythonBackend};
use vayren_shell::research_state;
use vayren_shell::startup::{self, SharedBackend, SingleInstanceOutcome, StartupBannerState};
use vayren_shell::{shell, ShellScreen};

/// Paint the SYSTEM broker panel from the authoritative EC2 session — the
/// same unified snapshot LIVE reads, so the two screens cannot disagree.
///
/// The credential form is rebuilt from the venue schema (labels + secrecy,
/// values never cross: saved fields stay blank and untouched inputs keep
/// the gateway's stored values). The (broker, key order) the CONNECT button
/// submits is stashed in `form`; secrets travel only inside the
/// authenticated `connect_broker` command.
/// Whether a LOCAL backend system snapshot may paint the broker panel.
///
/// With a gateway link the EC2 session is authoritative, so a local answer
/// (this PC's own vault token) must never repaint the panel: it reintroduced
/// exactly the bug where the panel showed the LOCAL session's
/// "Manage Connection" while the EC2 session said LOGIN_REQUIRED, so the
/// CONNECT button looked live but could never do anything. Without a link
/// the local backend IS the authority and must keep painting.
fn local_system_paints_panel(has_gateway_link: bool) -> bool {
    !has_gateway_link
}

/// Paint the SYSTEM broker panel from the authoritative EC2 session.
///
/// Writes the WHOLE field set — including the CTA label and environment —
/// so no value from an earlier local paint can survive: every displayed
/// fact belongs to the session that owns the panel.
fn apply_authoritative_broker_ui(
    ui: &vayren_shell::AppWindow,
    sections: &serde_json::Value,
    auth: &vayren_shell::remote_live::BrokerAuthority,
    form: &Rc<RefCell<vayren_shell::remote_live::RemoteBrokerForm>>,
) {
    use vayren_domain::broker_connection::{connection_state, progress_steps};
    use vayren_shell::remote_live::session_verdict;
    let verdict = session_verdict(auth);
    // Client-side venue cooldown: an HTTP 429 must never turn repeated
    // CONNECT clicks into another burst against the venue. A current gateway
    // sends RATE_LIMITED + retry_after_s; an older one sends LOGIN_REQUIRED
    // with last_error_kind/last_error evidence — both are honoured here.
    let retry_remaining = match form.try_borrow_mut() {
        Ok(mut slot) => {
            if slot.broker_id != auth.broker_id {
                slot.retry_until = None;
                slot.rate_limit_version = 0;
                slot.rate_limit_streak = 0;
            }
            slot.observe_session(&auth.session)
        }
        Err(_) => 0,
    };
    let cooling = retry_remaining > 0;
    let venue_label = if auth.display_name.is_empty() {
        auth.broker_id.to_uppercase()
    } else {
        auth.display_name.clone()
    };
    let cooling_message =
        format!("{venue_label} rate limited the login request — retry in {retry_remaining}s.");
    ui.set_conn_pill_label(
        if cooling {
            format!("Rate Limited — {retry_remaining}s")
        } else {
            verdict.pill_label.clone()
        }
        .into(),
    );
    ui.set_conn_pill_tone(if cooling { 3 } else { verdict.pill_tone });
    ui.set_conn_is_connected(verdict.connected);
    ui.set_conn_is_degraded(verdict.is_degraded);
    ui.set_conn_is_failed(verdict.failed || cooling);
    ui.set_conn_error_message(
        if cooling {
            cooling_message.clone()
        } else if verdict.failed {
            verdict.status_message.clone()
        } else {
            String::new()
        }
        .into(),
    );
    ui.set_conn_status_message(
        if cooling {
            cooling_message
        } else {
            verdict.status_message.clone()
        }
        .into(),
    );
    ui.set_conn_description(verdict.description.clone().into());
    let state = connection_state(
        auth.session
            .get("state")
            .and_then(|v| v.as_str())
            .unwrap_or(""),
        auth.fields_configured,
    );
    ui.set_conn_progress(
        Rc::new(slint::VecModel::from(
            progress_steps(state)
                .into_iter()
                .map(|s| vayren_shell::ProgressStepView {
                    index: s.index,
                    title: s.title.into(),
                    subtitle: s.subtitle.into(),
                    state: s.state,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_conn_broker_id(auth.broker_id.clone().into());
    ui.set_conn_display_name(auth.display_name.clone().into());
    let authoritative_default = sections
        .get("broker_session")
        .and_then(|s| s.get("broker_id"))
        .and_then(|v| v.as_str())
        .filter(|s| !s.trim().is_empty())
        .map(str::to_lowercase)
        .unwrap_or_else(|| auth.broker_id.clone());
    ui.set_conn_default_id(authoritative_default.into());
    ui.set_conn_mark(
        auth.display_name
            .chars()
            .next()
            .map(|c| c.to_uppercase().to_string())
            .unwrap_or_default()
            .into(),
    );
    ui.set_conn_venue_subtitle(
        sections
            .get("brokers")
            .and_then(|v| v.as_array())
            .and_then(|rows| {
                rows.iter().find(|row| {
                    row.get("id")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .eq_ignore_ascii_case(&auth.broker_id)
                })
            })
            .and_then(|row| row.get("venue_subtitle"))
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .into(),
    );
    // The EC2 session owns its environment label; a stale "PAPER" left from
    // the local store is exactly the kind of lie this panel must not show.
    ui.set_conn_env_label("EC2 LIVE".into());
    ui.set_conn_fields(
        Rc::new(slint::VecModel::from(
            auth.field_keys
                .iter()
                .enumerate()
                .map(|(i, key)| vayren_shell::CredentialFieldView {
                    key: key.clone().into(),
                    label: auth.field_labels.get(i).cloned().unwrap_or_default().into(),
                    placeholder: "".into(),
                    secret: auth.field_secret.get(i).copied().unwrap_or(false),
                    required: auth.field_required.get(i).copied().unwrap_or(false),
                    saved: auth.fields_configured,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_conn_saved_sentinel(vayren_shell::shell::SAVED_CREDENTIAL_SENTINEL.into());
    const SAVED_SENTINEL: &str = vayren_shell::shell::SAVED_CREDENTIAL_SENTINEL;
    let prev_broker_id = form
        .try_borrow()
        .map(|f| f.broker_id.clone())
        .unwrap_or_default();
    let switched_broker = !prev_broker_id.eq_ignore_ascii_case(&auth.broker_id);
    let getters: [fn(&vayren_shell::AppWindow) -> slint::SharedString; 6] = [
        vayren_shell::AppWindow::get_broker_field_v0,
        vayren_shell::AppWindow::get_broker_field_v1,
        vayren_shell::AppWindow::get_broker_field_v2,
        vayren_shell::AppWindow::get_broker_field_v3,
        vayren_shell::AppWindow::get_broker_field_v4,
        vayren_shell::AppWindow::get_broker_field_v5,
    ];
    let setters: [fn(&vayren_shell::AppWindow, slint::SharedString); 6] = [
        vayren_shell::AppWindow::set_broker_field_v0,
        vayren_shell::AppWindow::set_broker_field_v1,
        vayren_shell::AppWindow::set_broker_field_v2,
        vayren_shell::AppWindow::set_broker_field_v3,
        vayren_shell::AppWindow::set_broker_field_v4,
        vayren_shell::AppWindow::set_broker_field_v5,
    ];
    for i in 0..6 {
        if i < auth.field_keys.len() {
            let current = getters[i](ui);
            if switched_broker || current.is_empty() {
                if auth.fields_configured {
                    setters[i](ui, SAVED_SENTINEL.into());
                } else if switched_broker {
                    setters[i](ui, "".into());
                }
            }
        } else if switched_broker {
            setters[i](ui, "".into());
        }
    }
    // CTA: the ONE next action for THIS session. DISCONNECTED and
    // LOGIN_REQUIRED must offer a working "Connect to <venue>" control —
    // never the CONNECTED-only "Manage Connection", which cannot act.
    ui.set_conn_cta_label(
        if cooling {
            format!("Retry in {retry_remaining}s")
        } else if verdict.failed {
            "Retry".to_string()
        } else {
            vayren_domain::broker_connection::cta_label(state, &auth.display_name)
        }
        .into(),
    );
    ui.set_conn_cta_arrow(!verdict.in_progress && !verdict.failed && !cooling);
    // Every disconnected, not-yet-failed state can be retried: the click
    // reaches EC2 through the gateway and reports loading, then the truth.
    // While the venue cooldown is armed, a click would only burn quota, so
    // the control stays disabled until the advertised delay elapses.
    ui.set_conn_cta_enabled(!verdict.in_progress && !cooling);
    ui.set_conn_form_enabled(!verdict.in_progress);
    // DISCONNECT is only offered when there is a session to end.
    ui.set_conn_disconnect_visible(verdict.connected);
    ui.set_conn_disconnect_enabled(verdict.connected);
    // Sidebar rows: same row facts as the legacy list, but the authoritative
    // row carries the verdict so the list can never contradict the panel.
    let brokers_list: Vec<vayren_shell::BrokerRowView> =
        if let Some(arr) = sections.get("brokers").and_then(|v| v.as_array()) {
            arr.iter()
                .map(|item| {
                    let id = item
                        .get("id")
                        .and_then(|s| s.as_str())
                        .unwrap_or("")
                        .to_string();
                    let dname = item
                        .get("display_name")
                        .or_else(|| item.get("name"))
                        .and_then(|s| s.as_str())
                        .unwrap_or(&id)
                        .to_string();
                    if id == auth.broker_id {
                        return vayren_shell::BrokerRowView {
                            id: id.clone().into(),
                            display_name: dname.clone().into(),
                            mark: dname
                                .chars()
                                .next()
                                .map(|c| c.to_uppercase().to_string())
                                .unwrap_or_else(|| "?".into())
                                .into(),
                            venue_subtitle: item
                                .get("venue_subtitle")
                                .and_then(|s| s.as_str())
                                .unwrap_or("")
                                .into(),
                            status_label: verdict.pill_label.clone().into(),
                            status_tone: verdict.pill_tone,
                            selected: true,
                            connected: verdict.connected,
                        };
                    }
                    let is_conn = item
                        .get("connected")
                        .and_then(|c| c.as_bool())
                        .unwrap_or(false);
                    vayren_shell::BrokerRowView {
                        id: id.clone().into(),
                        display_name: dname.clone().into(),
                        mark: dname
                            .chars()
                            .next()
                            .map(|c| c.to_uppercase().to_string())
                            .unwrap_or_else(|| "?".into())
                            .into(),
                        venue_subtitle: item
                            .get("venue_subtitle")
                            .and_then(|s| s.as_str())
                            .unwrap_or("")
                            .into(),
                        status_label: (if is_conn {
                            "Connected"
                        } else {
                            "Not Connected"
                        })
                        .into(),
                        status_tone: if is_conn { 1 } else { 0 },
                        selected: false,
                        connected: is_conn,
                    }
                })
                .collect()
        } else {
            vec![vayren_shell::BrokerRowView {
                id: auth.broker_id.clone().into(),
                display_name: auth.display_name.clone().into(),
                mark: auth
                    .display_name
                    .chars()
                    .next()
                    .map(|c| c.to_uppercase().to_string())
                    .unwrap_or_else(|| "?".into())
                    .into(),
                venue_subtitle: "".into(),
                status_label: verdict.pill_label.clone().into(),
                status_tone: verdict.pill_tone,
                selected: true,
                connected: verdict.connected,
            }]
        };
    ui.set_conn_brokers(Rc::new(slint::VecModel::from(brokers_list)).into());
    if let Ok(mut slot) = form.try_borrow_mut() {
        // Preserve the cooldown fields observed above; only the target
        // venue + credential schema are replaced by each projection.
        slot.broker_id = auth.broker_id.clone();
        slot.keys = auth.field_keys.clone();
    }
}

#[cfg(test)]
fn sync_broker_ui(
    ui: &vayren_shell::AppWindow,
    sections: &serde_json::Value,
    form: &Rc<RefCell<vayren_shell::remote_live::RemoteBrokerForm>>,
) {
    sync_broker_ui_selected(ui, sections, form, None, false);
}

fn sync_broker_ui_selected(
    ui: &vayren_shell::AppWindow,
    sections: &serde_json::Value,
    form: &Rc<RefCell<vayren_shell::remote_live::RemoteBrokerForm>>,
    preferred_id: Option<&str>,
    stale: bool,
) {
    // Authoritative EC2 session first: SYSTEM reads the same unified
    // snapshot LIVE reads, so the two screens cannot disagree. Legacy
    // `broker` below is only for older gateways without the section.
    if let Some(auth) = vayren_shell::remote_live::authoritative_broker_for(sections, preferred_id)
    {
        apply_authoritative_broker_ui(ui, sections, &auth, form);
        if stale && ui.get_conn_is_connected() {
            ui.set_conn_pill_label("Connected (Stale)".into());
            ui.set_conn_pill_tone(2);
            ui.set_conn_is_degraded(true);
            ui.set_conn_status_message(
                "Gateway snapshot stale — awaiting fresh broker verification.".into(),
            );
        }
        return;
    }
    let Some(b) = sections.get("broker").and_then(|v| v.as_object()) else {
        return;
    };
    let status = b.get("status").and_then(|s| s.as_str()).unwrap_or("");
    let reason = b.get("reason").and_then(|r| r.as_str()).unwrap_or("");
    let connected = b
        .get("connected")
        .and_then(|c| c.as_bool())
        .unwrap_or(false);
    let account_id = b.get("account_id").and_then(|a| a.as_str()).unwrap_or("");
    let name = b.get("name").and_then(|n| n.as_str()).unwrap_or("FYERS");
    let r_lower = reason.to_lowercase();
    let is_auth_fail = !connected
        && (r_lower.contains("auth")
            || r_lower.contains("credential")
            || r_lower.contains("expired")
            || r_lower.contains("rejected")
            || r_lower.contains("mismatch")
            || r_lower.contains("invalid")
            || r_lower.contains("unauthorized")
            || r_lower.contains("token")
            || (r_lower.contains("failed")
                && !r_lower.contains("market_data")
                && !r_lower.contains("market data")));
    let is_timeout = (r_lower.contains("timeout")
        || r_lower.contains("timed out")
        || r_lower.contains("unreachable"))
        && !is_auth_fail;

    if is_timeout {
        ui.set_conn_pill_label("Connection Failed (Timeout)".into());
        ui.set_conn_pill_tone(3);
        ui.set_conn_is_connected(false);
        ui.set_conn_is_failed(true);
        ui.set_conn_form_enabled(true);
        ui.set_conn_cta_enabled(true);
        ui.set_conn_error_message(reason.into());
        ui.set_conn_status_message(
            format!("Connection timed out: {reason}. Check network/venue status and retry.").into(),
        );
        ui.set_conn_description(
            "Broker API timed out / venue unreachable. Check network connectivity and retry."
                .into(),
        );
        ui.set_conn_progress(
            std::rc::Rc::new(slint::VecModel::from(
                vayren_domain::broker_connection::progress_steps(
                    vayren_domain::broker_connection::ConnectionState::Failed,
                )
                .into_iter()
                .map(|s| vayren_shell::ProgressStepView {
                    index: s.index,
                    title: s.title.into(),
                    subtitle: s.subtitle.into(),
                    state: s.state,
                })
                .collect::<Vec<_>>(),
            ))
            .into(),
        );
    } else if connected && status == "CONNECTED" && !is_auth_fail {
        ui.set_conn_pill_label("Connected".into());
        ui.set_conn_pill_tone(1);
        ui.set_conn_is_connected(true);
        ui.set_conn_is_failed(false);
        ui.set_conn_error_message("".into());
        ui.set_conn_status_message(if !reason.is_empty() {
            format!("Connection verified: {reason}").into()
        } else {
            "Connection verified.".into()
        });
        ui.set_conn_description(if !account_id.is_empty() {
            format!("Connected: authenticated as {account_id}").into()
        } else {
            "Account connected and verified. Ready to trade.".into()
        });
        ui.set_conn_progress(
            std::rc::Rc::new(slint::VecModel::from(
                vayren_domain::broker_connection::progress_steps(
                    vayren_domain::broker_connection::ConnectionState::Connected,
                )
                .into_iter()
                .map(|s| vayren_shell::ProgressStepView {
                    index: s.index,
                    title: s.title.into(),
                    subtitle: s.subtitle.into(),
                    state: s.state,
                })
                .collect::<Vec<_>>(),
            ))
            .into(),
        );
    } else if is_auth_fail || status == "ERROR" || status == "CONNECTION FAILED" {
        ui.set_conn_pill_label("Connection Failed".into());
        ui.set_conn_pill_tone(3);
        ui.set_conn_is_connected(false);
        ui.set_conn_is_failed(true);
        ui.set_conn_form_enabled(true);
        ui.set_conn_cta_enabled(true);
        ui.set_conn_error_message(reason.into());
        ui.set_conn_status_message(
            format!("Authentication failed: {reason}. Check your credentials and try again.")
                .into(),
        );
        ui.set_conn_description("Connection failed. Review the details and retry.".into());
        ui.set_conn_progress(
            std::rc::Rc::new(slint::VecModel::from(
                vayren_domain::broker_connection::progress_steps(
                    vayren_domain::broker_connection::ConnectionState::Failed,
                )
                .into_iter()
                .map(|s| vayren_shell::ProgressStepView {
                    index: s.index,
                    title: s.title.into(),
                    subtitle: s.subtitle.into(),
                    state: s.state,
                })
                .collect::<Vec<_>>(),
            ))
            .into(),
        );
    } else if status == "DISCONNECTED" || !connected {
        ui.set_conn_pill_label("Not Connected".into());
        ui.set_conn_pill_tone(0);
        ui.set_conn_is_connected(false);
        ui.set_conn_is_failed(false);
        ui.set_conn_error_message(reason.into());
        ui.set_conn_status_message(if !reason.is_empty() {
            format!("Disconnected: {reason}").into()
        } else {
            "Disconnected. Enter credentials to connect.".into()
        });
        ui.set_conn_description(
            format!(
                "Connect your {} account to start trading.",
                name.to_uppercase()
            )
            .into(),
        );
        ui.set_conn_progress(
            std::rc::Rc::new(slint::VecModel::from(
                vayren_domain::broker_connection::progress_steps(
                    vayren_domain::broker_connection::ConnectionState::NotConfigured,
                )
                .into_iter()
                .map(|s| vayren_shell::ProgressStepView {
                    index: s.index,
                    title: s.title.into(),
                    subtitle: s.subtitle.into(),
                    state: s.state,
                })
                .collect::<Vec<_>>(),
            ))
            .into(),
        );
    }

    // Keep sidebar broker rows in sync with the authoritative backend state
    let brokers_list: Vec<vayren_shell::BrokerRowView> =
        if let Some(arr) = sections.get("brokers").and_then(|v| v.as_array()) {
            arr.iter()
                .map(|item| {
                    let id = item
                        .get("id")
                        .and_then(|s| s.as_str())
                        .unwrap_or("")
                        .to_string();
                    let dname = item
                        .get("display_name")
                        .or_else(|| item.get("name"))
                        .and_then(|s| s.as_str())
                        .unwrap_or(&id)
                        .to_string();
                    let is_conn = item
                        .get("connected")
                        .and_then(|c| c.as_bool())
                        .unwrap_or(false);
                    let selected = item
                        .get("selected")
                        .and_then(|c| c.as_bool())
                        .unwrap_or(false)
                        || id.to_lowercase() == name.to_lowercase();
                    vayren_shell::BrokerRowView {
                        id: id.clone().into(),
                        display_name: dname.clone().into(),
                        mark: dname
                            .chars()
                            .next()
                            .map(|c| c.to_uppercase().to_string())
                            .unwrap_or_else(|| "?".into())
                            .into(),
                        venue_subtitle: item
                            .get("venue_subtitle")
                            .and_then(|s| s.as_str())
                            .unwrap_or("")
                            .into(),
                        status_label: (if is_conn {
                            "Connected"
                        } else {
                            "Not Connected"
                        })
                        .into(),
                        status_tone: if is_conn { 1 } else { 0 },
                        selected,
                        connected: is_conn,
                    }
                })
                .collect()
        } else {
            vec![
                vayren_shell::BrokerRowView {
                    id: "fyers".into(),
                    display_name: "FYERS".into(),
                    mark: "F".into(),
                    venue_subtitle: "FYERS API v3".into(),
                    status_label: (if connected {
                        "Connected"
                    } else {
                        "Not Connected"
                    })
                    .into(),
                    status_tone: if connected { 1 } else { 0 },
                    selected: true,
                    connected,
                },
                vayren_shell::BrokerRowView {
                    id: "zerodha".into(),
                    display_name: "Zerodha".into(),
                    mark: "Z".into(),
                    venue_subtitle: "Kite Connect".into(),
                    status_label: "Not Connected".into(),
                    status_tone: 0,
                    selected: false,
                    connected: false,
                },
            ]
        };
    ui.set_conn_brokers(std::rc::Rc::new(slint::VecModel::from(brokers_list)).into());
}

/// Read a `--name value` / `--name=value` CLI argument.
fn arg_value(argv: &[String], name: &str) -> Option<String> {
    let mut index = 0;
    while index < argv.len() {
        let arg = argv[index].as_str();
        if let Some(value) = arg.strip_prefix(&format!("{name}=")) {
            return Some(value.to_string());
        }
        if arg == name && index + 1 < argv.len() {
            return Some(argv[index + 1].clone());
        }
        index += 1;
    }
    None
}

/// The user's home directory.
///
/// `USERPROFILE` is the Windows variable; on every other platform it does not
/// exist, so the old `USERPROFILE` lookup fell back to `"."` and wrote
/// `./.vayren/data` — i.e. the data directory landed in whatever CWD the app
/// happened to be launched from. `HOME` is the portable name on unix.
fn home_dir() -> String {
    #[cfg(windows)]
    let raw = std::env::var("USERPROFILE").ok();
    #[cfg(not(windows))]
    let raw = std::env::var("HOME").ok();
    raw.filter(|home| !home.trim().is_empty())
        .unwrap_or_else(|| ".".to_string())
}

fn default_data_dir() -> String {
    // Same precedence as the Python launcher: explicit flags (handled by the
    // caller) → VAYREN_DATA_DIR → legacy workstation folder when present →
    // per-user default. Never invents data: a missing folder surfaces as a
    // backend honest-empty snapshot, never as fabricated bars.
    if let Ok(dir) = std::env::var("VAYREN_DATA_DIR") {
        if !dir.trim().is_empty() {
            return dir;
        }
    }
    let legacy = std::path::Path::new(r"D:\ZerodhaTradingData");
    if legacy.is_dir() {
        return legacy.to_string_lossy().into_owned();
    }
    format!("{}/.vayren/data", home_dir())
}

fn default_strategy_dir() -> String {
    // Same precedence as the Python launcher: explicit flags (handled by the
    // caller) → VAYREN_STRATEGIES → legacy workstation folder when present →
    // per-user default. Without the legacy step a direct exe launch resolved
    // to an empty home folder while the launcher resolved to the real
    // library, so the same OBR file was visible in one path and missing in
    // the other. No new location is introduced: this mirrors
    // tools/launch_native.py::default_strategy_dir exactly.
    if let Ok(dir) = std::env::var("VAYREN_STRATEGIES") {
        if !dir.trim().is_empty() {
            return dir;
        }
    }
    let legacy = std::path::Path::new(r"D:\VAYREN_STRATEGIES");
    if legacy.is_dir() {
        return legacy.to_string_lossy().into_owned();
    }
    format!("{}/.vayren/strategies", home_dir())
}

/// Requested closed-history limit of the most recent full snapshot — the
/// index BASIS of the bars/markers this shell currently shows.
///
/// Live provisional appends grow `bars.len()` past the backend's closed
/// count, so a viewport request must reuse this tracked limit verbatim:
/// deriving it from `bars.len()` tail-shifts the backend list by one bar
/// and draws every marker one candle ahead of its event candle.
#[derive(Debug, Clone)]
struct SnapshotLimitTracker(std::sync::Arc<std::sync::Mutex<Option<i64>>>);

impl SnapshotLimitTracker {
    fn new(initial: Option<i64>) -> Self {
        Self(std::sync::Arc::new(std::sync::Mutex::new(initial)))
    }

    fn record(&self, sent: Option<i64>) {
        *self.0.lock().unwrap_or_else(|p| p.into_inner()) = sent;
    }

    fn viewport_limit(&self) -> Option<i64> {
        *self.0.lock().unwrap_or_else(|p| p.into_inner())
    }
}

/// Parse the `--limit` CLI value.
///
/// A garbage value used to parse to `None`, which the bridge reads as "no
/// limit" — so `--limit abc` silently turned a bounded startup fetch into an
/// UNBOUNDED one (the backend would try to load the symbol's entire history).
/// An explicit flag that cannot be understood is an error, not a default.
fn parse_limit(raw: Option<String>) -> Result<Option<i64>, String> {
    let Some(raw) = raw else {
        return Ok(None);
    };
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err("--limit was given with no value".to_string());
    }
    let parsed: i64 = trimmed
        .parse()
        .map_err(|_| format!("--limit must be a whole number of bars, got '{raw}'"))?;
    if parsed < 0 {
        return Err(format!("--limit must be >= 0, got {parsed}"));
    }
    Ok(Some(parsed))
}

#[cfg(test)]
mod universe_action_tests {
    use super::parse_universe_action;

    #[test]
    fn parses_strategy_id_and_symbols() {
        let parsed =
            parse_universe_action(r#"universe:{"strategy_id":"OBR","symbols":["RELIANCE","TCS"]}"#);
        assert_eq!(
            parsed,
            Some((
                "OBR".to_string(),
                vec!["RELIANCE".to_string(), "TCS".to_string()],
                0
            ))
        );
    }

    #[test]
    fn empty_universe_is_a_valid_clear() {
        let parsed = parse_universe_action(r#"universe:{"strategy_id":"OBR","symbols":[]}"#);
        assert_eq!(parsed, Some(("OBR".to_string(), vec![], 0)));
    }

    #[test]
    fn refuses_action_without_strategy() {
        assert_eq!(
            parse_universe_action(r#"universe:{"symbols":["TCS"]}"#),
            None
        );
        assert_eq!(
            parse_universe_action(r#"universe:{"strategy_id":"  ","symbols":[]}"#),
            None
        );
    }

    #[test]
    fn refuses_non_universe_and_malformed_input() {
        assert_eq!(parse_universe_action("symbols:TCS,INFY"), None);
        assert_eq!(parse_universe_action("universe:not-json"), None);
    }

    #[test]
    fn snapshot_limit_tracker_keeps_closed_basis_through_provisional() {
        use super::SnapshotLimitTracker;
        // Full snapshot basis: 1500 closed bars. A live provisional append
        // grows bars.len() to 1501 in the chart, but the viewport request
        // must still send the tracked 1500 — sending 1501 tail-shifts the
        // backend list by one older bar and draws every marker one candle
        // ahead of its event candle.
        let tracker = SnapshotLimitTracker::new(Some(1500));
        assert_eq!(tracker.viewport_limit(), Some(1500));
        // Backfill replaces the basis wholesale; viewport follows the new
        // sent limit exactly.
        tracker.record(Some(7500));
        assert_eq!(tracker.viewport_limit(), Some(7500));
        // A fresh interactive snapshot (refresh / stock switch) re-bases.
        tracker.record(Some(1500));
        assert_eq!(tracker.viewport_limit(), Some(1500));
        // Clones share the same basis (dispatch closures capture clones).
        let clone = tracker.clone();
        clone.record(Some(9000));
        assert_eq!(tracker.viewport_limit(), Some(9000));
    }
}

/// Parse one queued `universe:{"strategy_id":..,"symbols":[..]}` action.
/// Returns None for anything without a non-empty strategy ID, so a universe
/// can never be saved to an unnamed or wrong strategy.
fn parse_universe_action(raw: &str) -> Option<(String, Vec<String>, u64)> {
    let body = raw.strip_prefix("universe:")?;
    let value: serde_json::Value = serde_json::from_str(body).ok()?;
    let strategy = value.get("strategy_id")?.as_str()?.trim().to_string();
    if strategy.is_empty() {
        return None;
    }
    let symbols = value
        .get("symbols")?
        .as_array()?
        .iter()
        .filter_map(|v| v.as_str().map(str::to_string))
        .collect();
    let expected_revision = value
        .get("expected_revision")
        .and_then(|v| v.as_u64())
        .unwrap_or(0);
    Some((strategy, symbols, expected_revision))
}

/// Identity of one market fetch. The reply carries the same identity so a
/// late answer can be checked against the CURRENT chart selection/viewport
/// instead of blindly overwriting newer local state.
#[derive(Debug, Clone)]
struct MarketFetchMeta {
    id: u64,
    generation: u64,
    symbol: Option<String>,
    timeframe: Option<String>,
}

/// Reject a reply that belongs to a different symbol/timeframe than the one
/// the user is looking at now. `expected` comes from the request; `current`
/// is the optimistic local selection. A full snapshot reports
/// `selected_symbol`; a viewport reply reports `symbol`.
fn market_reply_context_matches(
    data: &Option<serde_json::Value>,
    meta: &MarketFetchMeta,
    current_symbol: &str,
    current_timeframe: &str,
) -> bool {
    let Some(data) = data else { return true };
    let response_symbol = data
        .get("symbol")
        .and_then(|v| v.as_str())
        .or_else(|| data.get("selected_symbol").and_then(|v| v.as_str()))
        .unwrap_or("");
    let response_timeframe = data.get("timeframe").and_then(|v| v.as_str()).unwrap_or("");
    if let Some(expected) = meta.symbol.as_deref() {
        if !current_symbol.is_empty() && !expected.eq_ignore_ascii_case(current_symbol) {
            return false;
        }
        if !response_symbol.is_empty() && !response_symbol.eq_ignore_ascii_case(expected) {
            return false;
        }
    }
    if let Some(expected) = meta.timeframe.as_deref() {
        if !current_timeframe.is_empty() && !expected.eq_ignore_ascii_case(current_timeframe) {
            return false;
        }
        if !response_timeframe.is_empty() && !response_timeframe.eq_ignore_ascii_case(expected) {
            return false;
        }
    }
    if !current_symbol.is_empty()
        && !response_symbol.is_empty()
        && !response_symbol.eq_ignore_ascii_case(current_symbol)
    {
        return false;
    }
    if !current_timeframe.is_empty()
        && !response_timeframe.is_empty()
        && !response_timeframe.eq_ignore_ascii_case(current_timeframe)
    {
        return false;
    }
    true
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    startup::install_panic_hook();
    // Monitor queries must run in physical pixels: set DPI awareness before
    // any window exists so startup placement is not planned in a virtualized
    // 96-DPI coordinate space on scaled displays.
    vayren_shell::window_geometry::ensure_dpi_awareness();

    // Explicit flags win; otherwise env vars; otherwise per-user defaults
    // (same precedence family as the Python CLI).
    let argv: Vec<String> = std::env::args().skip(1).collect();
    startup::log_startup(&format!("main enter argv={argv:?}"));
    let data_dir = arg_value(&argv, "--data-dir").unwrap_or_else(default_data_dir);
    let strategy_dir = arg_value(&argv, "--strategy-dir").unwrap_or_else(default_strategy_dir);
    // An unparseable --limit is rejected BEFORE the backend is spawned: a
    // silent "no limit" would start an unbounded history fetch the user never
    // asked for.
    let snapshot_limit: Option<i64> = match parse_limit(arg_value(&argv, "--limit")) {
        Ok(limit) => limit,
        Err(message) => {
            eprintln!("vayren-shell: {message}");
            return Err(message.into());
        }
    };
    const DEFAULT_INTERACTIVE_BARS: i64 = 1500;
    let interactive_limit: Option<i64> = snapshot_limit.or(Some(DEFAULT_INTERACTIVE_BARS));
    // Basis of the bars list Rust shows; updated at every full-snapshot
    // dispatch (fast switch, backfill, indicator action, startup).
    let snapshot_limit_tracker = SnapshotLimitTracker::new(interactive_limit);

    println!("VAYREN starting...");
    println!("Data dir: {}", data_dir);
    println!("Strategy dir: {}", strategy_dir);

    // Launch mode is owned by the remote-client launch contract (ONE decision
    // point): explicit `--remote-ui` / `--remote` win, `--local` forces the
    // developer loop, legacy `--data-dir` / `--strategy-dir` shortcuts keep
    // their local backend, and otherwise the PACKAGED build (feature
    // `packaged-remote`, set when the release EXE is built) goes remote on
    // its own while developer builds stay local. Shortcuts carry no token
    // and no endpoint by design — configuration lives in the OS credential
    // store plus the built-in default, never in argv.
    let is_packaged_remote = cfg!(feature = "packaged-remote");
    let remote_gateway_url =
        match vayren_remote_client::launch::resolve_launch_mode(&argv, is_packaged_remote) {
            vayren_remote_client::launch::LaunchMode::Remote { url } => Some(url),
            vayren_remote_client::launch::LaunchMode::Probe { url } => {
                // Read-only smoke probe: hello → welcome → snapshot → brief
                // subscribe, without spawning a backend, opening the UI, or
                // sending any command.
                return vayren_shell::remote_source::run_remote_probe(&url)
                    .map_err(|err| err.into());
            }
            vayren_remote_client::launch::LaunchMode::Local => None,
        };

    // Enforce single desktop instance per data directory so rapid repeated
    // shortcut clicks focus the existing window instead of spawning colliding
    // Python backends. CLI probe and visual-check invocations bypass this guard.
    let _single_instance_guard = match startup::acquire_single_instance(&data_dir, &argv) {
        SingleInstanceOutcome::DuplicateFocused => {
            println!("VAYREN is already running for {data_dir} — focused existing window.");
            return Ok(());
        }
        SingleInstanceOutcome::Primary(guard) => Some(guard),
        SingleInstanceOutcome::Bypassed => None,
    };

    // Production Startup Assertion: In a packaged remote build, if --local was NOT
    // explicitly provided, remote_gateway_url MUST be Some(url). Silent fallback
    // to Local mode is strictly prohibited.
    #[cfg(feature = "packaged-remote")]
    if !argv
        .iter()
        .any(|arg| arg == vayren_remote_client::launch::LOCAL_FLAG)
    {
        assert!(
            remote_gateway_url.is_some(),
            "PRODUCTION STARTUP ASSERTION FAILED: Packaged build must default to LaunchMode::Remote when --local is absent"
        );
    }

    if let Some(ref url) = remote_gateway_url {
        println!("VAYREN starting (PRODUCTION REMOTE DESKTOP CLIENT)...");
        println!("Gateway: {url}");
        // Historical Download always runs on the local Windows worker reading
        // D:\ZerodhaTradingData\<SYMBOL>.db, using EC2 only as a read-only
        // broker candle/symbol proxy when no local broker is connected.
        if std::env::var_os(vayren_remote_client::launch::REMOTE_URL_ENV_VAR).is_none() {
            std::env::set_var(vayren_remote_client::launch::REMOTE_URL_ENV_VAR, url);
        }
        if std::env::var_os(vayren_remote_client::TOKEN_ENV_VAR).is_none() {
            if let Ok(token) = vayren_remote_client::resolve_remote_token() {
                std::env::set_var(vayren_remote_client::TOKEN_ENV_VAR, token);
            }
        }
    } else {
        println!("VAYREN starting in DEVELOPMENT / LOCAL MODE (local Python backend)...");
        println!("[DEV MODE NOTICE] Operating in local mode. Official production desktop runs remote by default.");
    }

    // Non-blocking backend slot: window opens immediately before Python spawn
    // finishes; Retry swaps in a fresh child cleanly if startup times out or
    // fails without silently exiting under `windows_subsystem = "windows"`.
    let backend: Arc<SharedBackend> = Arc::new(SharedBackend::empty());
    let startup_gen = Arc::new(AtomicU64::new(1));
    let window_closed = Arc::new(AtomicBool::new(false));
    let explicit_symbol = arg_value(&argv, "--symbol");
    let (saved_ui, settings_restore_report) =
        vayren_shell::ui_settings::UiSettings::load_with_report(
            &vayren_shell::ui_settings::default_settings_path(),
        );
    if let Some(report) = settings_restore_report.as_deref() {
        eprintln!("UI settings restore error: {report}");
    }
    let settings_writer = vayren_shell::ui_settings::SettingsWriter::with_base(
        vayren_shell::ui_settings::default_settings_path(),
        Some(saved_ui.clone()),
    );
    let snapshot_symbol = explicit_symbol
        .clone()
        .or_else(|| saved_ui.selected_symbol.clone());
    let snapshot_timeframe =
        arg_value(&argv, "--timeframe").or_else(|| saved_ui.chart_timeframe.clone());
    let restore_payload = if let Some(report) = settings_restore_report.as_ref() {
        Some(serde_json::json!({
            "schema_version": vayren_shell::ui_settings::MARKET_CHART_SCHEMA_VERSION,
            "indicators": [vayren_shell::ui_settings::default_volume_indicator(0)],
            "restore_error": report,
        }))
    } else if let Some(chart) = saved_ui.market_chart.as_ref() {
        serde_json::to_value(chart).ok()
    } else {
        Some(serde_json::json!({
            "schema_version": vayren_shell::ui_settings::MARKET_CHART_SCHEMA_VERSION,
            "indicators": [vayren_shell::ui_settings::default_volume_indicator(0)],
        }))
    };
    let mut market_state = market::MarketState::default();
    market_state.restore_watchlist_settings(
        saved_ui
            .watchlists
            .iter()
            .map(|w| (w.name.clone(), w.symbols.clone()))
            .collect(),
        saved_ui.active_watchlist.clone(),
        saved_ui.selected_symbol.clone(),
        saved_ui.pinned_symbols.clone(),
    );
    if let Some(chart) = saved_ui.market_chart.as_ref() {
        if let Some(mode) = chart.scale_mode.as_deref() {
            market_state.scale_mode = match mode {
                "percent" => market::ChartScaleMode::Percent,
                "log" => market::ChartScaleMode::Logarithmic,
                _ => market::ChartScaleMode::Regular,
            };
        }
        if let Some(panel) = chart.panel_visible {
            market_state.panel_visible = panel;
        }
        if let Some(viewport) = chart.viewport.as_ref() {
            market_state.restore_viewport(viewport.first, viewport.count, viewport.follow_latest);
        }
        for row in &chart.indicators {
            let raw_name = if row.name.is_empty() {
                row.id.as_str()
            } else {
                row.name.as_str()
            };
            let norm = market::normalize_indicator_name(raw_name);
            if row.id.eq_ignore_ascii_case("volume") || norm == "Vol" {
                market_state.indicators.push(market::IndicatorEntry {
                    id: "volume".to_string(),
                    name: "Vol".to_string(),
                    visible: row.visible,
                    order: row.order,
                    available: true,
                    error: String::new(),
                });
                let mut rows = market::default_volume_settings_rows();
                for spec in &mut rows {
                    if let Some(&val) = row.parameters.get(&spec.key) {
                        if val.is_finite() {
                            spec.value = val.clamp(spec.min, spec.max);
                        }
                    }
                }
                market_state
                    .indicator_params
                    .insert("Vol".to_string(), rows);
            }
        }
    } else {
        // No saved chart section at all (fresh install, or settings were
        // unreadable and quarantined): Volume is the documented default.
        // A saved v2 chart WITHOUT Volume never reaches this branch, so an
        // explicitly removed pane stays removed across restarts.
        market_state.ensure_default_volume();
    }
    market_state.sync_download_from_market(true);
    let market_view = market::project(&market_state);
    println!(
        "Initializing Slint UI immediately (saved hint: '{}' '{}', watchlists={})...",
        market_state.selected_symbol,
        market_state.timeframe,
        market_view.watchlists.len(),
    );
    let (ui, renderer_report) = vayren_shell::shell::init_renderer_with_fallback(
        || vayren_shell::AppWindow::new().map_err(|e| e.to_string()),
        || std::env::set_var("SLINT_BACKEND", "winit-software"),
    )
    .map_err(|e| -> Box<dyn std::error::Error> { e.into() })?;
    println!(
        "Renderer initialized: backend={} fallback={} attempts={}",
        renderer_report.backend_used, renderer_report.used_fallback, renderer_report.attempts
    );
    startup::log_startup(&format!(
        "renderer ready backend={} fallback={} attempts={}",
        renderer_report.backend_used, renderer_report.used_fallback, renderer_report.attempts
    ));
    // Restore the saved window bounds (clamped into the visible work
    // area by window_geometry) before forcing the maximized launch
    // state below; the plan's size is the restore size, so no fixed
    // logical size is forced here.
    let initial_window_plan = vayren_shell::window_geometry::plan_restore(saved_ui.window.as_ref());
    vayren_shell::window_geometry::apply_window_plan(&ui.window(), &initial_window_plan);
    // Launch cleanly maximized within the visible work area. The shell's
    // preferred size (1280x800 logical px in app.slint) is only a restore
    // size: at 150% DPI it is 1920x1200 physical px, larger than a
    // 1920x1080 screen, so a plain preferred-size window opens clipped
    // off the right/bottom edges with its title-bar buttons unreachable
    // (and a shortcut's "Run: Maximized" cannot help — winit creates the
    // window from its own attributes, ignoring the shortcut's show state).
    // Requesting the maximized state before `run()` lets the OS size the
    // window to the monitor work area (taskbar excluded) in physical
    // pixels, so DPI scaling needs no logical-size math here. Applying
    // the geometry plan above first also marks the size explicit, which
    // stops Slint's first-show preferred-size resize from clearing the
    // maximized state (winit un-maximizes on an inner-size request).
    ui.window().set_maximized(true);
    let startup_banner_state = Rc::new(RefCell::new(StartupBannerState::loading(
        1,
        "Starting VAYREN backend and loading workspace…",
    )));
    startup::apply_startup_banner(&ui, &startup_banner_state.borrow());
    let zoom = Rc::new(RefCell::new(
        vayren_shell::viewport::ChartViewportZoom::default(),
    ));
    // VISUAL-CHECK fixtures are reachable only via the explicit CLI flag
    // and are watermarked in the UI; the normal path never shows results
    // without the engine bridge. A fixture bypasses the backend snapshot.
    let visual_kind = argv
        .iter()
        .find_map(|a| a.strip_prefix("--visual-check=").map(str::to_owned));
    let lab_state = match visual_kind.as_deref() {
        Some(kind) => {
            let fixture = shell::visual_fixture(kind);
            ui.set_visual_check_label(
                format!("VISUAL CHECK — DEMO DATA ({kind}) — NOT REAL RESULTS").into(),
            );
            fixture
        }
        None => shell::demo_lab_state(),
    };
    let lab_state = Rc::new(RefCell::new(lab_state));
    // Async fetch bus: interaction fetches run on worker threads (the UI
    // thread never blocks on the backend), results return through the
    // channel and apply on the UI thread via the poll timer below. Each
    // request carries a per-kind sequence; stale arrivals lose to newer
    // requests — latest state wins, obsolete renders never happen.
    #[derive(Debug)]
    enum FetchResult {
        StartupBanner(u64, Result<Option<String>, String>),
        StartupMarket(u64, serde_json::Value),
        StartupLab(u64, serde_json::Value),
        StartupPortfolio(u64, serde_json::Value),
        StartupResearch(u64, serde_json::Value),
        StartupLive(u64, serde_json::Value),
        Market(MarketFetchMeta, Option<serde_json::Value>),
        MarketDelta(u64, Option<serde_json::Value>),
        RecoveryHealth(u64, bool, Option<serde_json::Value>),
        /// Viewport-only overlay answer. Coalesced by the viewport gate so at
        /// most one request is in flight and the latest generation wins.
        MarketViewport(MarketFetchMeta, Option<serde_json::Value>),
        /// Keyset-paginated older historical candles strictly before cursor.
        OlderBars(MarketFetchMeta, Option<serde_json::Value>),
        /// Historical-Download snapshot from the composition service: `(seq, is_poll, data)`.
        Download(u64, bool, Option<serde_json::Value>),
        LabSelect(u64, Option<serde_json::Value>),
        LabRun(u64, Option<serde_json::Value>),
        LabCoverage(u64, String, Option<serde_json::Value>),
        LabCompile(u64, Option<serde_json::Value>),
        LabTradeBars(
            u64,
            vayren_domain::ForensicSliceKey,
            Option<serde_json::Value>,
        ),
        Portfolio(u64, Option<serde_json::Value>),
        PortfolioTradeBars(
            u64,
            vayren_domain::ForensicSliceKey,
            Option<serde_json::Value>,
        ),
        /// Result of one stock-universe save: `(strategy_id, saved, error)`.
        /// The domain drops a reply whose strategy is no longer selected.
        LabUniverse(String, bool, String, Option<u64>, Vec<String>),
        /// A measured progress event, applied on the UI thread as it arrives.
        /// The run sequence rides along so a progress event from a SUPERSEDED
        /// run can be dropped: without it, a run that was cancelled and
        /// restarted could have its old run's late progress applied on top of
        /// the new run, showing a completed count that belongs to a backtest
        /// the user no longer has on screen.
        LabProgress(u64, serde_json::Value),
        /// Live log/done frames streamed by the preserved download engine.
        DownloadProgress(u64, serde_json::Value),
        /// Broker select/refresh answers: moved OFF the UI thread (the old
        /// handlers blocked on `lock_send` inside the callback, freezing the
        /// window for the whole backend round-trip).
        System(Option<serde_json::Value>),
        /// The live service's own answer to a host-mode UI action, or to the
        /// periodic live poll below. It is the truth about what happened,
        /// so it replaces the optimistic local state instead of layering
        /// on top of it. The sequence keeps overlapping answers ordered:
        /// a stale arrival never overwrites a newer snapshot.
        Live(u64, Option<serde_json::Value>),
    }
    let (fetch_tx, fetch_rx) = mpsc::channel::<FetchResult>();
    let market_seq = Arc::new(AtomicU64::new(0));
    let market_delta_seq = Arc::new(AtomicU64::new(0));
    let recovery_health_seq = Arc::new(AtomicU64::new(0));
    let download_seq = Arc::new(AtomicU64::new(0));
    let live_seq = Arc::new(AtomicU64::new(0));
    let lab_coverage_seq = Arc::new(AtomicU64::new(0));
    let lab_trade_bars_seq = Arc::new(AtomicU64::new(0));
    let portfolio_seq = Arc::new(AtomicU64::new(0));
    let portfolio_trade_bars_seq = Arc::new(AtomicU64::new(0));
    let lab_select_seq = Arc::new(AtomicU64::new(0));
    let lab_run_seq = Arc::new(AtomicU64::new(0));
    fn spawn_fetch(
        backend: &Arc<SharedBackend>,
        tx: &mpsc::Sender<FetchResult>,
        command: BackendCommand,
        wrap: impl FnOnce(Option<serde_json::Value>) -> FetchResult + Send + 'static,
    ) {
        let backend = Arc::clone(backend);
        let tx = tx.clone();
        std::thread::spawn(move || {
            let data = match SharedBackend::lock_send(&backend, command) {
                Ok(response) => match response {
                    BackendResponse::MarketSnapshot { data }
                    | BackendResponse::MarketDelta { data }
                    | BackendResponse::RecoveryHealth { data }
                    | BackendResponse::ViewportUpdate { data }
                    | BackendResponse::OlderBars { data }
                    | BackendResponse::TradeBars { data }
                    | BackendResponse::DownloadSnapshot { data }
                    | BackendResponse::LabSnapshot { data }
                    | BackendResponse::LabCoverage { data }
                    | BackendResponse::StrategyValidated { data }
                    | BackendResponse::SystemSnapshot { data } => Some(data),
                    BackendResponse::Error { data } => {
                        eprintln!("Fetch backend error: {}", data.message);
                        None
                    }
                    other => {
                        eprintln!("Fetch unexpected response ({other:?})");
                        None
                    }
                },
                Err(err) => {
                    eprintln!("Fetch failed: {err}");
                    None
                }
            };
            let _ = tx.send(wrap(data));
        });
    }
    // Lab refetch closures (same snapshot shape as startup; selection pulls
    // the strategy workspace WITH the current config, RUN executes a real
    // backend backtest).
    let fetch_lab_workspace: Rc<dyn Fn(shell::LabSelectRequest)> = Rc::new({
        let backend = Arc::clone(&backend);
        let tx = fetch_tx.clone();
        let seq = Arc::clone(&lab_select_seq);
        move |request: shell::LabSelectRequest| {
            let id = seq.fetch_add(1, Ordering::SeqCst) + 1;
            spawn_fetch(
                &backend,
                &tx,
                BackendCommand::SelectLabStrategy {
                    strategy: request.strategy,
                    symbols: request.symbols,
                    timeframe: Some(request.timeframe).filter(|s| !s.is_empty()),
                    start: Some(request.start).filter(|s| !s.is_empty()),
                    end: Some(request.end).filter(|s| !s.is_empty()),
                    capital: request.capital,
                    mode: request.mode,
                    parameters: request.parameters.into_iter().collect(),
                },
                move |data| FetchResult::LabSelect(id, data),
            );
        }
    });
    // RUN is the one command that STREAMS: a 500+ symbol run occupies the
    // backend for minutes, so every measured `lab_progress` event is pushed
    // straight to the UI instead of the screen sitting on a dead "RUNNING".
    let fetch_lab_run: Rc<dyn Fn(shell::LabRunRequest)> = Rc::new({
        let backend = Arc::clone(&backend);
        let tx = fetch_tx.clone();
        let seq = Arc::clone(&lab_run_seq);
        let state_for_run = lab_state.clone();
        move |request: shell::LabRunRequest| {
            let id = seq.fetch_add(1, Ordering::SeqCst) + 1;
            state_for_run.borrow_mut().bind_active_run_id(id);
            let command = BackendCommand::RunBacktest {
                strategy: request.strategy,
                symbols: request.symbols,
                timeframe: Some(request.timeframe).filter(|s| !s.is_empty()),
                start: Some(request.start).filter(|s| !s.is_empty()),
                end: Some(request.end).filter(|s| !s.is_empty()),
                capital: request.capital,
                mode: request.mode,
                parameters: request.parameters.into_iter().collect(),
            };
            let backend = Arc::clone(&backend);
            let tx = tx.clone();
            std::thread::spawn(move || {
                let progress_tx = tx.clone();
                let error_tx = tx.clone();
                let data = SharedBackend::lock_send_streaming(
                    &backend,
                    command,
                    move |event| {
                        let _ = progress_tx.send(FetchResult::LabProgress(id, event));
                    },
                    move |message| {
                        eprintln!("Run progress without data ({message})");
                        let _ = error_tx.send(FetchResult::LabProgress(
                            id,
                            serde_json::json!({"stage": "failed", "error": message}),
                        ));
                    },
                );
                let payload = match data {
                    Ok(BackendResponse::LabSnapshot { data })
                    | Ok(BackendResponse::MarketSnapshot { data }) => Some(data),
                    Ok(BackendResponse::Error { data }) => {
                        eprintln!("Run failed: {}", data.message);
                        // Surface the rejection on the RUN bar; a worker
                        // error is not a silent failed job.
                        Some(serde_json::json!({
                            "run": "failed",
                            "cfg_edit": {"config_error": format!("Run failed: {}", data.message)}
                        }))
                    }
                    Ok(other) => {
                        eprintln!("Run unexpected response ({other:?})");
                        Some(serde_json::json!({
                            "run": "failed",
                            "cfg_edit": {"config_error": format!("Run failed: unexpected response ({other:?})")}
                        }))
                    }
                    Err(err) => {
                        eprintln!("Run failed: {err}");
                        Some(serde_json::json!({
                            "run": "failed",
                            "cfg_edit": {"config_error": format!("Run failed: {err}")}
                        }))
                    }
                };
                let _ = tx.send(FetchResult::LabRun(id, payload));
            });
        }
    });
    // Data-completeness probe for the §02 strip: the backend counts real rows
    // for the current selection, `lab.rs` turns the counts plus the window into
    // the percentage. Absent measurement leaves the strip hidden.
    let fetch_lab_trade_bars: Rc<dyn Fn(lab::TradeBarsRequest)> = Rc::new({
        let backend = Arc::clone(&backend);
        let tx = fetch_tx.clone();
        let seq = Arc::clone(&lab_trade_bars_seq);
        move |request: lab::TradeBarsRequest| {
            // Keep domain request_id in the atomic guard so stale responses are dropped.
            seq.store(request.request_id, Ordering::SeqCst);
            let key = request.key.clone();
            let req_id = request.request_id;
            let params_map = if request.parameters.is_empty() {
                None
            } else {
                let mut m = serde_json::Map::new();
                for (k, v) in request.parameters {
                    if let Some(n) = serde_json::Number::from_f64(v) {
                        m.insert(k, serde_json::Value::Number(n));
                    }
                }
                (!m.is_empty()).then_some(m)
            };
            let strategy = (!request.strategy.trim().is_empty()).then_some(request.strategy);
            let mode = (!request.mode.trim().is_empty()).then_some(request.mode);
            spawn_fetch(
                &backend,
                &tx,
                BackendCommand::LoadTradeBars {
                    symbol: request.symbol,
                    timeframe: request.timeframe,
                    entry_ts: request.entry_ts,
                    exit_ts: request.exit_ts,
                    strategy,
                    mode,
                    parameters: params_map,
                    pre_bars: request.pre_bars,
                    post_bars: request.post_bars,
                    request_id: req_id,
                },
                move |data| FetchResult::LabTradeBars(req_id, key, data),
            );
        }
    });
    let fetch_portfolio_refresh: Rc<dyn Fn()> = Rc::new({
        let backend = Arc::clone(&backend);
        let tx = fetch_tx.clone();
        let seq = Arc::clone(&portfolio_seq);
        move || {
            let id = seq.fetch_add(1, Ordering::SeqCst) + 1;
            spawn_fetch(
                &backend,
                &tx,
                BackendCommand::GetPortfolioSnapshot,
                move |data| FetchResult::Portfolio(id, data),
            );
        }
    });
    let fetch_portfolio_trade_bars: Rc<dyn Fn(vayren_domain::portfolio_afml::AfmlForensicRequest)> =
        Rc::new({
            let backend = Arc::clone(&backend);
            let tx = fetch_tx.clone();
            let seq = Arc::clone(&portfolio_trade_bars_seq);
            move |request: vayren_domain::portfolio_afml::AfmlForensicRequest| {
                let req_id = request.request_id;
                let key = request.key;
                seq.store(req_id, Ordering::SeqCst);
                let strategy = (!request.strategy.trim().is_empty()).then_some(request.strategy);
                let mode = (!request.mode.trim().is_empty()).then_some(request.mode);
                spawn_fetch(
                    &backend,
                    &tx,
                    BackendCommand::LoadTradeBars {
                        symbol: request.symbol,
                        timeframe: request.timeframe,
                        entry_ts: request.entry_ts,
                        exit_ts: request.exit_ts,
                        strategy,
                        mode,
                        parameters: None,
                        pre_bars: request.pre_bars,
                        post_bars: request.post_bars,
                        request_id: req_id,
                    },
                    move |data| FetchResult::PortfolioTradeBars(req_id, key, data),
                );
            }
        });
    let fetch_lab_coverage: Rc<dyn Fn(shell::LabCoverageRequest)> = Rc::new({
        let backend = Arc::clone(&backend);
        let tx = fetch_tx.clone();
        let seq = Arc::clone(&lab_coverage_seq);
        move |request: shell::LabCoverageRequest| {
            let id = seq.fetch_add(1, Ordering::SeqCst) + 1;
            let req_key = lab::coverage_key_for(
                &request.symbols,
                &request.timeframe,
                &request.start,
                &request.end,
            );
            spawn_fetch(
                &backend,
                &tx,
                BackendCommand::LabCoverage {
                    symbols: request.symbols,
                    timeframe: Some(request.timeframe).filter(|s| !s.is_empty()),
                    start: Some(request.start).filter(|s| !s.is_empty()),
                    end: Some(request.end).filter(|s| !s.is_empty()),
                    full: request.full,
                },
                move |data| FetchResult::LabCoverage(id, req_key, data),
            );
        }
    });
    let fetch_lab_coverage_ack = fetch_lab_coverage.clone();
    // CANCEL: the backend polls this flag between symbols, so the stop is
    // graceful and a partial run is reported as cancelled, never as complete.
    // Fire-and-forget on a worker thread: `headless.py` emits no standalone
    // reply for `cancel_backtest`, so `lock_send` previously timed out after
    // 120s and killed the healthy Python backend process.
    let fetch_lab_cancel: Rc<dyn Fn()> = Rc::new({
        let backend = Arc::clone(&backend);
        move || {
            let backend = Arc::clone(&backend);
            std::thread::spawn(move || {
                if let Err(err) = SharedBackend::lock_send_cancel(&backend) {
                    eprintln!("Cancel request failed: {err}");
                }
            });
        }
    });
    let fetch_lab_save: Rc<dyn Fn(String, String)> = Rc::new({
        let backend = Arc::clone(&backend);
        let tx = fetch_tx.clone();
        let seq = Arc::clone(&lab_select_seq);
        move |strategy: String, code: String| {
            let id = seq.fetch_add(1, Ordering::SeqCst) + 1;
            spawn_fetch(
                &backend,
                &tx,
                BackendCommand::SaveLabStrategy { strategy, code },
                move |data| FetchResult::LabSelect(id, data),
            );
        }
    });
    // Portfolio, Research, Live, and System start non-blocking with honest
    // empty/initial state; background startup populates each slice as soon as
    // the local backend responds.
    let portfolio_state = Rc::new(RefCell::new(portfolio::PortfolioState::default()));
    let mut research_state = research_state::demo_research_state();
    let has_env_research_bundle = if let Some(bundle) = research_state::load_snapshot_from_env() {
        research_state::apply_snapshot(&mut research_state, bundle);
        true
    } else {
        false
    };
    let research_state = Rc::new(RefCell::new(research_state));
    let is_remote = remote_gateway_url.is_some();
    let live_state = if is_remote {
        vayren_shell::remote_live::init_remote_state()
    } else {
        shell::demo_live_state()
    };
    let live_state = Rc::new(RefCell::new(live_state));
    let remote_rx = if let Some(url) = remote_gateway_url {
        live_state.borrow_mut().gateway.url = url.clone();
        live_state.borrow_mut().gateway.status = "CONNECTING".to_string();
        ui.set_server_status(slint::SharedString::from("CONNECTING"));
        ui.set_server_status_tone(2);
        ui.set_worker_status(slint::SharedString::from("UNKNOWN"));
        ui.set_worker_status_tone(0);
        ui.set_server_host_label(extract_host_label(&url).into());
        let (remote_tx, remote_rx) = mpsc::channel::<vayren_shell::remote_live::RemoteUiUpdate>();
        // Control commands cross to the pump thread (it owns the socket) and
        // come back as CommandAck. The gateway authorizes each one.
        let (command_tx, command_rx) = mpsc::channel::<vayren_shell::remote_live::RemoteCommand>();
        vayren_shell::remote_live::spawn_remote_bootstrap(url, remote_tx, command_rx);
        Some((remote_rx, command_tx))
    } else {
        ui.set_server_host_label("".into());
        None
    };
    // A cloneable handle for interactions that are wired BEFORE the fetch
    // timer takes ownership of `remote_rx`. In remote mode SYSTEM's broker
    // selection must reach the GATEWAY's own store — otherwise the desktop
    // writes the local selection file while LIVE keeps resolving the
    // gateway's separate one, and the two disagree.
    let remote_command_tx: Option<mpsc::Sender<vayren_shell::remote_live::RemoteCommand>> =
        remote_rx.as_ref().map(|(_, tx)| tx.clone());
    let broker_form = Rc::new(RefCell::new(
        vayren_shell::remote_live::RemoteBrokerForm::default(),
    ));
    let server_op_pending = Arc::new(Mutex::new(Option::<Instant>::None));
    let restart_sm = Rc::new(RefCell::new(
        vayren_shell::restart_state::RestartStateMachine::new(),
    ));
    let selected_remote_broker: Rc<RefCell<Option<String>>> = Rc::new(RefCell::new(None));
    let latest_remote_sections: Rc<RefCell<Option<serde_json::Value>>> =
        Rc::new(RefCell::new(None));
    let initial_health_requested = Rc::new(RefCell::new(false));
    let silent_health_inflight = Rc::new(RefCell::new(false));
    let auth_stuck_since: Rc<RefCell<Option<(String, Instant, Option<Instant>)>>> =
        Rc::new(RefCell::new(None));
    let broker_session_guard = Rc::new(RefCell::new(
        vayren_shell::remote_live::BrokerSessionVersionGuard::default(),
    ));
    let last_synced_broker_key: Rc<RefCell<String>> = Rc::new(RefCell::new(String::new()));
    {
        let on_portfolio_enter = fetch_portfolio_refresh.clone();
        shell::wire_with_settings_and_hook(&ui, settings_writer.clone(), move |screen| {
            if screen == ShellScreen::Portfolio {
                on_portfolio_enter();
            }
        });
    }
    shell::wire_zoom(&ui, zoom.clone());
    shell::wire_lab_with_forensic(
        &ui,
        lab_state.clone(),
        fetch_lab_workspace,
        fetch_lab_run,
        fetch_lab_coverage,
        fetch_lab_cancel,
        fetch_lab_save,
        fetch_lab_trade_bars,
    );
    shell::wire_portfolio(&ui, portfolio_state.clone());
    shell::wire_research(&ui, research_state.clone());
    let live_cmd_tx = remote_command_tx.clone();
    shell::wire_live_with_dispatcher(&ui, live_state.clone(), move |st| {
        if let Some(cmd_tx) = live_cmd_tx.as_ref() {
            vayren_shell::remote_live::dispatch_pending_actions(st, cmd_tx);
        }
    });
    shell::apply(&ui, &shell::demo_snapshot());
    let connection_workspace = BrokerWorkspace::empty();
    // Viewport-only overlay recompiles: declare generation/pending state before `fetch_market`
    // so switching symbols/timeframes immediately invalidates older async overlay work.
    let viewport_in_flight = Arc::new(AtomicBool::new(false));
    let viewport_generation = Arc::new(AtomicU64::new(0));
    let viewport_pending = Arc::new(std::sync::Mutex::new(None::<(usize, usize, u64)>));
    let older_generation = Arc::new(AtomicU64::new(0));
    let older_in_flight = Rc::new(RefCell::new(String::new()));
    let backfill_key = Rc::new(RefCell::new(String::new()));

    // Phase-1 fast symbol/timeframe snapshot: bounded recent bars first (`include_strategy=false`),
    // followed asynchronously by Phase-2 `ViewportUpdate` overlays if indicators are active.
    let fetch_market: Rc<dyn Fn(Option<String>, Option<String>)> = Rc::new({
        let backend = Arc::clone(&backend);
        let tx = fetch_tx.clone();
        let seq = Arc::clone(&market_seq);
        let vp_gen = Arc::clone(&viewport_generation);
        let vp_pending = Arc::clone(&viewport_pending);
        let older_gen = Arc::clone(&older_generation);
        let older_key = older_in_flight.clone();
        let bf_key = backfill_key.clone();
        let limit_tracker = snapshot_limit_tracker.clone();
        move |symbol: Option<String>, timeframe: Option<String>| {
            limit_tracker.record(interactive_limit);
            vp_gen.fetch_add(1, Ordering::SeqCst);
            older_gen.fetch_add(1, Ordering::SeqCst);
            *vp_pending.lock().unwrap() = None;
            older_key.borrow_mut().clear();
            bf_key.borrow_mut().clear();
            let id = seq.fetch_add(1, Ordering::SeqCst) + 1;
            let meta = MarketFetchMeta {
                id,
                generation: 0,
                symbol: symbol.clone(),
                timeframe: timeframe.clone(),
            };
            spawn_fetch(
                &backend,
                &tx,
                BackendCommand::GetMarketSnapshot {
                    symbol,
                    timeframe,
                    limit: interactive_limit,
                    restore: None,
                    include_symbols: Some(false),
                    include_strategy: Some(false),
                    fast_switch: Some(true),
                },
                move |data| FetchResult::Market(meta, data),
            );
        }
    });
    // Historical-Download wires ALWAYS run on the local Windows Python worker
    // against D:\ZerodhaTradingData\<SYMBOL>.db (never reading/writing EC2
    // candle DBs). In remote mode the local worker borrows EC2's connected
    // broker session read-only for NSE symbols and missing candle ranges.
    // A single FIFO worker serializes wire execution (`dl:sync-watchlists` before
    // `dl:refresh`) so concurrent OS threads cannot overtake each other.
    let (dl_wire_tx, dl_wire_rx) = mpsc::channel::<(u64, String)>();
    let dl_poll_active = Arc::new(AtomicBool::new(false));
    let dl_barrier_seq = Arc::new(AtomicU64::new(0));
    {
        let backend = Arc::clone(&backend);
        let result_tx = fetch_tx.clone();
        let poll_seq = Arc::clone(&download_seq);
        let poll_active = Arc::clone(&dl_poll_active);
        std::thread::spawn(move || {
            for (id, wire) in dl_wire_rx {
                let command = BackendCommand::DownloadAction {
                    action: serde_json::Value::String(wire.clone()),
                };
                let p_tx = result_tx.clone();
                let e_tx = result_tx.clone();
                let data = SharedBackend::lock_send_streaming(
                    &backend,
                    command,
                    move |event| {
                        let _ = p_tx.send(FetchResult::DownloadProgress(id, event));
                    },
                    move |message| {
                        let _ = e_tx.send(FetchResult::DownloadProgress(
                            id,
                            serde_json::json!({"kind": "log", "line": message}),
                        ));
                    },
                );
                let payload = match data {
                    Ok(BackendResponse::DownloadSnapshot { data }) => Some(data),
                    Ok(BackendResponse::Error { data }) => {
                        eprintln!("Download failed: {}", data.message);
                        None
                    }
                    Ok(other) => {
                        eprintln!("Download unexpected response ({other:?})");
                        None
                    }
                    Err(err) => {
                        eprintln!("Download failed: {err}");
                        None
                    }
                };
                let is_busy = payload
                    .as_ref()
                    .and_then(|v| v.get("busy"))
                    .and_then(|v| v.as_bool())
                    .unwrap_or(false);
                let _ = result_tx.send(FetchResult::Download(id, false, payload));
                if (wire == "dl:download"
                    || wire == "dl:include-missing"
                    || wire == "dl:retry"
                    || wire == "dl:retry-failed"
                    || wire == "dl:resume"
                    || wire == "dl:verify"
                    || wire.starts_with("dl:symbol-action:"))
                    && is_busy
                    && !poll_active.swap(true, Ordering::SeqCst)
                {
                    let backend = Arc::clone(&backend);
                    let poll_tx = result_tx.clone();
                    let poll_seq = Arc::clone(&poll_seq);
                    let poll_active = Arc::clone(&poll_active);
                    std::thread::spawn(move || {
                        let mut active = true;
                        while active {
                            std::thread::sleep(std::time::Duration::from_millis(400));
                            let poll_id = poll_seq.fetch_add(1, Ordering::SeqCst) + 1;
                            let p_tx = poll_tx.clone();
                            let e_tx = poll_tx.clone();
                            let poll_res = SharedBackend::lock_send_streaming(
                                &backend,
                                BackendCommand::GetDownloadSnapshot,
                                move |event| {
                                    let _ =
                                        p_tx.send(FetchResult::DownloadProgress(poll_id, event));
                                },
                                move |message| {
                                    let _ = e_tx.send(FetchResult::DownloadProgress(
                                        poll_id,
                                        serde_json::json!({"kind": "log", "line": message}),
                                    ));
                                },
                            );
                            match poll_res {
                                Ok(BackendResponse::DownloadSnapshot { data }) => {
                                    active =
                                        data.get("busy").and_then(|v| v.as_bool()).unwrap_or(false);
                                    let _ = poll_tx.send(FetchResult::Download(
                                        poll_id,
                                        true,
                                        Some(data),
                                    ));
                                }
                                _ => break,
                            }
                            if active {
                                std::thread::sleep(std::time::Duration::from_millis(250));
                            }
                        }
                        poll_active.store(false, Ordering::SeqCst);
                    });
                }
            }
        });
    }
    let fetch_download: Rc<dyn Fn(String)> = Rc::new({
        let backend = Arc::clone(&backend);
        let result_tx = fetch_tx.clone();
        let seq = Arc::clone(&download_seq);
        let barrier = Arc::clone(&dl_barrier_seq);
        let dl_wire_tx = dl_wire_tx.clone();
        move |wire: String| {
            let id = seq.fetch_add(1, Ordering::SeqCst) + 1;
            if wire == "dl:download"
                || wire == "dl:include-missing"
                || wire == "dl:retry"
                || wire == "dl:retry-failed"
                || wire == "dl:resume"
                || wire == "dl:verify"
                || wire == "dl:cancel"
                || wire == "dl:pause"
                || wire == "dl:discard-continuity"
                || wire.starts_with("dl:watchlist:")
                || wire.starts_with("dl:stock-mode:")
                || wire.starts_with("dl:symbol-action:")
            {
                barrier.store(id, Ordering::SeqCst);
            }
            if wire == "dl:cancel" || wire == "dl:pause" || wire == "dl:discard-continuity" {
                // Control actions MUST NEVER queue behind dl_wire_rx FIFO work.
                let backend = Arc::clone(&backend);
                let tx = result_tx.clone();
                std::thread::Builder::new()
                    .name("vayren-dl-ctrl".into())
                    .spawn(move || {
                        let p_tx = tx.clone();
                        let e_tx = tx.clone();
                        let res = SharedBackend::lock_send_streaming(
                            &backend,
                            BackendCommand::DownloadAction {
                                action: serde_json::Value::String(wire),
                            },
                            move |event| {
                                let _ = p_tx.send(FetchResult::DownloadProgress(id, event));
                            },
                            move |message| {
                                let _ = e_tx.send(FetchResult::DownloadProgress(
                                    id,
                                    serde_json::json!({"kind": "log", "line": message}),
                                ));
                            },
                        );
                        let payload = match res {
                            Ok(BackendResponse::DownloadSnapshot { data }) => Some(data),
                            _ => None,
                        };
                        let _ = tx.send(FetchResult::Download(id, false, payload));
                    })
                    .ok();
                return;
            }
            let _ = dl_wire_tx.send((id, wire));
        }
    });
    let market_state = Rc::new(RefCell::new(market_state));
    let current_workspace = Rc::new(RefCell::new(connection_workspace));
    let dispatch_indicator: Rc<dyn Fn(String)> = Rc::new({
        let backend = Arc::clone(&backend);
        let tx = fetch_tx.clone();
        let seq = Arc::clone(&market_seq);
        let state = market_state.clone();
        let limit_tracker = snapshot_limit_tracker.clone();
        move |wire: String| {
            let (symbol, timeframe) = {
                let st = state.borrow();
                let sym = (!st.selected_symbol.is_empty()).then(|| st.selected_symbol.clone());
                let tf = (!st.timeframe.is_empty()).then(|| st.timeframe.clone());
                (sym, tf)
            };
            let id = seq.fetch_add(1, Ordering::SeqCst) + 1;
            let meta = MarketFetchMeta {
                id,
                generation: 0,
                symbol: symbol.clone(),
                timeframe: timeframe.clone(),
            };
            // This snapshot replaces bars+markers together (same backend
            // basis either way), then becomes the tracked basis for later
            // viewport requests — record exactly what was sent.
            let sent_limit = snapshot_limit.or_else(|| {
                let cur = state.borrow().bars.len() as i64;
                Some(cur.max(DEFAULT_INTERACTIVE_BARS))
            });
            limit_tracker.record(sent_limit);
            spawn_fetch(
                &backend,
                &tx,
                BackendCommand::MarketAction {
                    action: wire,
                    symbol,
                    timeframe,
                    limit: sent_limit,
                    restore: None,
                    visible_start: None,
                    visible_end: None,
                    compact: Some(true),
                    fast_switch: Some(false),
                },
                move |data| FetchResult::Market(meta, data),
            );
        }
    });
    let spawn_viewport: Rc<dyn Fn(usize, usize, u64)> = {
        let backend = Arc::clone(&backend);
        let tx = fetch_tx.clone();
        let seq = Arc::clone(&market_seq);
        let state = market_state.clone();
        let limit_tracker = snapshot_limit_tracker.clone();
        Rc::new(move |first: usize, count: usize, generation: u64| {
            let (symbol, timeframe) = {
                let st = state.borrow();
                let sym = (!st.selected_symbol.is_empty()).then(|| st.selected_symbol.clone());
                let tf = (!st.timeframe.is_empty()).then(|| st.timeframe.clone());
                (sym, tf)
            };
            let id = seq.fetch_add(1, Ordering::SeqCst) + 1;
            let meta = MarketFetchMeta {
                id,
                generation,
                symbol: symbol.clone(),
                timeframe: timeframe.clone(),
            };
            spawn_fetch(
                &backend,
                &tx,
                BackendCommand::ViewportUpdate {
                    symbol,
                    timeframe,
                    // Exact basis of the bars Rust currently shows — never
                    // bars.len(): live provisional appends inflate that by
                    // one, which would tail-shift the backend list and draw
                    // every marker one candle ahead of its event candle.
                    limit: limit_tracker.viewport_limit(),
                    visible_start: first as i64,
                    visible_end: first.saturating_add(count.max(1)) as i64,
                    generation,
                },
                move |data| FetchResult::MarketViewport(meta, data),
            );
        })
    };
    let dispatch_viewport: Rc<dyn Fn(usize, usize)> = {
        let in_flight = viewport_in_flight.clone();
        let pending = viewport_pending.clone();
        let generation = viewport_generation.clone();
        let spawn = spawn_viewport.clone();
        let state = market_state.clone();
        let backend = Arc::clone(&backend);
        let tx = fetch_tx.clone();
        let seq = Arc::clone(&market_seq);
        let older_gen = Arc::clone(&older_generation);
        let older_key = older_in_flight.clone();
        let _bf_key = backfill_key.clone();
        let _limit_tracker = snapshot_limit_tracker.clone();
        Rc::new(move |first: usize, count: usize| {
            // True keyset cursor pagination: NEVER race a full-history
            // `GetMarketSnapshot` against a `ViewportUpdate` sharing `last_market`.
            let older_req = {
                let st = state.borrow();
                st.older_bars_request().map(|(sym, tf, before_ts)| {
                    let chunk = if st.count >= 600 { 4000 } else { 2000 };
                    (sym, tf, before_ts, chunk)
                })
            };
            if let Some((sym, tf, before_ts, chunk)) = older_req {
                let key = format!("{sym}\u{1}{tf}\u{1}{before_ts}");
                let already_in_flight = *older_key.borrow() == key;
                if !already_in_flight {
                    *older_key.borrow_mut() = key;
                    state.borrow_mut().older_loading = true;
                    let id = seq.fetch_add(1, Ordering::SeqCst) + 1;
                    let g = older_gen.load(Ordering::SeqCst);
                    let meta = MarketFetchMeta {
                        id,
                        generation: g,
                        symbol: Some(sym.clone()),
                        timeframe: Some(tf.clone()),
                    };
                    spawn_fetch(
                        &backend,
                        &tx,
                        BackendCommand::LoadOlderBars {
                            symbol: sym,
                            timeframe: tf,
                            before: before_ts,
                            limit: chunk,
                            generation: g,
                        },
                        move |data| FetchResult::OlderBars(meta, data),
                    );
                }
            }
            let gen = generation.fetch_add(1, Ordering::SeqCst) + 1;
            *pending.lock().unwrap() = Some((first, count, gen));
            if !in_flight.swap(true, Ordering::SeqCst) {
                if let Some((f, c, g)) = pending.lock().unwrap().take() {
                    spawn(f, c, g);
                }
            }
        })
    };
    let viewport_finished: Rc<dyn Fn()> = {
        let in_flight = viewport_in_flight.clone();
        let pending = viewport_pending.clone();
        let spawn = spawn_viewport.clone();
        Rc::new(move || {
            in_flight.store(false, Ordering::SeqCst);
            if let Some((f, c, g)) = pending.lock().unwrap().take() {
                if !in_flight.swap(true, Ordering::SeqCst) {
                    spawn(f, c, g);
                }
            }
        })
    };
    let dispatch_viewport_timer = dispatch_viewport.clone();
    shell::apply_market(&ui, &market_state.borrow());
    shell::wire_market_with_settings(
        &ui,
        market_state.clone(),
        fetch_market.clone(),
        fetch_download,
        dispatch_indicator,
        dispatch_viewport,
        settings_writer.clone(),
    );
    {
        let ui_open = ui.as_weak();
        let market_open = fetch_market.clone();
        shell::wire_portfolio_afml(
            &ui,
            portfolio_state.clone(),
            fetch_portfolio_refresh.clone(),
            fetch_portfolio_trade_bars,
            Rc::new(move |symbol: String| {
                if let Some(ui) = ui_open.upgrade() {
                    shell::select(&ui, ShellScreen::Chart);
                }
                market_open(Some(symbol), None);
            }),
        );
    }
    let fetch_recovery_health: Rc<dyn Fn(String)> = Rc::new({
        let backend = Arc::clone(&backend);
        let tx = fetch_tx.clone();
        let seq = Arc::clone(&recovery_health_seq);
        move |sym: String| {
            let id = seq.fetch_add(1, Ordering::SeqCst) + 1;
            let symbol = (!sym.trim().is_empty()).then(|| sym.trim().to_string());
            spawn_fetch(
                &backend,
                &tx,
                BackendCommand::GetRecoveryHealth { symbol },
                move |data| FetchResult::RecoveryHealth(id, false, data),
            );
        }
    });
    let run_recovery_health: Rc<dyn Fn(String)> = Rc::new({
        let backend = Arc::clone(&backend);
        let tx = fetch_tx.clone();
        let seq = Arc::clone(&recovery_health_seq);
        move |sym: String| {
            let id = seq.fetch_add(1, Ordering::SeqCst) + 1;
            let symbol = (!sym.trim().is_empty()).then(|| sym.trim().to_string());
            spawn_fetch(
                &backend,
                &tx,
                BackendCommand::RunRecovery { symbol },
                move |data| FetchResult::RecoveryHealth(id, true, data),
            );
        }
    });
    shell::wire_market_recovery(
        &ui,
        market_state.clone(),
        fetch_recovery_health,
        run_recovery_health,
    );
    // Fetch-result pump: drains worker snapshots on the UI thread (50ms —
    // far below a frame budget, far above fetch latency). Latest-wins per
    // kind: a slow earlier request never overwrites a newer arrival.
    let fetch_timer = slint::Timer::default();
    {
        let weak = ui.as_weak();
        let market_state = market_state.clone();
        let lab_state = lab_state.clone();
        let portfolio_state = portfolio_state.clone();
        let research_state = research_state.clone();
        let live_state = live_state.clone();
        let current_workspace = current_workspace.clone();
        let startup_banner_timer = startup_banner_state.clone();
        let startup_gen_timer = Arc::clone(&startup_gen);
        let saved_ui_timer = saved_ui.clone();
        let explicit_symbol_empty = explicit_symbol.is_none();
        let snapshot_tf_timer = snapshot_timeframe.clone();
        let dl_wire_timer = dl_wire_tx.clone();
        let dl_poll_active_timer = Arc::clone(&dl_poll_active);
        let mut next_dl_cov_poll =
            std::time::Instant::now() + std::time::Duration::from_millis(500);
        let backend = backend.clone();
        let tx = fetch_tx.clone();
        let live_seq = Arc::clone(&live_seq);
        let viewport_done = viewport_finished.clone();
        let viewport_generation = viewport_generation.clone();
        let older_generation = older_generation.clone();
        let older_in_flight = older_in_flight.clone();
        // Reload the visible chart when a verified download completes so the
        // candles that were just committed are the ones on screen.
        let reload_market = fetch_market.clone();
        let mut last_market: u64 = 0;
        let mut last_market_viewport: u64 = 0;
        let mut last_market_delta: u64 = 0;
        let mut last_recovery_health: u64 = 0;
        let mut market_delta_busy: u32 = 0;
        let mut next_market_delta_poll =
            std::time::Instant::now() + std::time::Duration::from_millis(250);
        let pending_live_delta: std::cell::RefCell<Option<serde_json::Value>> =
            std::cell::RefCell::new(None);
        let delta_seq = Arc::clone(&market_delta_seq);
        // Unsolicited live-delta pushes from the Python worker: the bridge
        // reader routes `market_delta_push` lines here; the forwarder turns
        // each into the same FetchResult::MarketDelta the poll path uses.
        let (push_tx, push_rx) = std::sync::mpsc::channel::<BridgeResult<String>>();
        let last_delta_push: Arc<std::sync::Mutex<Option<std::time::Instant>>> =
            Arc::new(std::sync::Mutex::new(None));
        {
            let fwd_tx = tx.clone();
            let fwd_seq = Arc::clone(&delta_seq);
            let fwd_last = Arc::clone(&last_delta_push);
            std::thread::Builder::new()
                .name("vayren-delta-push".to_string())
                .spawn(move || {
                    while let Ok(line) = push_rx.recv() {
                        let Ok(line) = line else { continue };
                        let Ok(value) = serde_json::from_str::<serde_json::Value>(&line) else {
                            continue;
                        };
                        let Some(data) = value.get("data").cloned() else {
                            continue;
                        };
                        if let Ok(mut slot) = fwd_last.lock() {
                            *slot = Some(std::time::Instant::now());
                        }
                        let id = fwd_seq.fetch_add(1, Ordering::SeqCst) + 1;
                        let _ = fwd_tx.send(FetchResult::MarketDelta(id, Some(data)));
                    }
                })
                .ok();
        }
        let mut last_download: u64 = 0;
        let mut last_download_action: u64 = 0;
        let mut last_live: u64 = 0;
        // In-flight live answers (poll + actions) bound the backend load:
        // a new poll never starts while an answer is still travelling, so
        // a slow snapshot degrades to a slower cadence instead of a queue.
        let mut live_busy: u32 = 0;
        // The backend owns session truth (fills, P&L, events, broker edges,
        // kill-switch halts) and documents a 1s UI poll while idle — but no
        // poll existed, so a RUNNING session looked frozen until the next
        // click. The startup fetch just landed, so the first poll is one
        // interval out.
        let mut next_live_poll = std::time::Instant::now() + std::time::Duration::from_secs(1);
        let mut next_live_timer_tick =
            std::time::Instant::now() + std::time::Duration::from_secs(1);
        let mut last_select: u64 = 0;
        let mut last_run: u64 = 0;
        let mut last_coverage: u64 = 0;
        // Dropped stale progress events (seq-guard): a superseded run's late
        // event must never overwrite the current run's facts.
        let mut progress_dropped: u64 = 0;
        let run_seq = Arc::clone(&lab_run_seq);
        let coverage_seq = Arc::clone(&lab_coverage_seq);
        let fetch_coverage_timer = fetch_lab_coverage_ack.clone();
        let server_op_timer_pending = server_op_pending.clone();
        let timer_broker_form = broker_form.clone();
        let restart_sm_timer = restart_sm.clone();
        let sel_remote_timer = selected_remote_broker.clone();
        let latest_sec_timer = latest_remote_sections.clone();
        let init_health_timer = initial_health_requested.clone();
        let silent_health_timer = silent_health_inflight.clone();
        let auth_stuck_timer = auth_stuck_since.clone();
        let broker_guard_timer = broker_session_guard.clone();
        let synced_broker_timer = last_synced_broker_key.clone();
        let dl_seq_timer = Arc::clone(&download_seq);
        let dl_barrier_timer = Arc::clone(&dl_barrier_seq);
        fetch_timer.start(
            slint::TimerMode::Repeated,
            std::time::Duration::from_millis(15),
            move || {
                let Some(ui) = weak.upgrade() else { return };
                if market_state
                    .borrow_mut()
                    .download
                    .tick_cancel_timeout(std::time::Instant::now())
                {
                    shell::apply_market(&ui, &market_state.borrow());
                }
                if !restart_sm_timer.borrow().is_busy() {
                    if let Ok(mut pending) = server_op_timer_pending.try_lock() {
                        if let Some(t0) = *pending {
                            if t0.elapsed() > COMMAND_DEADLINE {
                                *pending = None;
                                ui.set_server_op_busy(false);
                                ui.set_server_op_tone(3);
                                ui.set_server_op_feedback(slint::SharedString::from(
                                    "✕ Gateway silent for 20s — outcome UNKNOWN; run Gateway Health or Retry",
                                ));
                            }
                        }
                    }
                } else {
                    let was_phase = restart_sm_timer.borrow().phase;
                    let directive = restart_sm_timer.borrow_mut().tick(Instant::now());
                    let sm_now = restart_sm_timer.borrow();
                    if sm_now.is_busy() || sm_now.phase != was_phase {
                        sync_restart_sm_ui(&ui, &sm_now);
                    }
                    if matches!(
                        directive,
                        vayren_shell::restart_state::RestartDirective::SendHealthVerify
                    ) {
                        if let Some((_, ref cmd_tx)) = remote_rx.as_ref() {
                            let _ = cmd_tx.send(vayren_shell::remote_live::RemoteCommand {
                                action: "server_op".to_string(),
                                params: serde_json::json!({ "op": "health" }),
                            });
                        }
                    }
                }
                // Lab compile requests: dispatch through existing ValidateStrategy
                // so "Compiling…" resolves cleanly with either valid status or
                // the real syntax/security error (never stuck forever).
                if let Some((rev, code)) = lab_state.borrow_mut().take_compile_request() {
                    spawn_fetch(
                        &backend,
                        &tx,
                        BackendCommand::ValidateStrategy { code },
                        move |data| FetchResult::LabCompile(rev, data),
                    );
                }
                // Lab stock-universe saves: drained here, sent on a worker,
                // answered through FetchResult::LabUniverse. Strategy Lab operates
                // against the backend regardless of whether Live streaming is remote.
                let universe_actions = lab_state.borrow_mut().drain_universe_actions();
                for raw in universe_actions {
                    match parse_universe_action(&raw) {
                        Some((strategy, symbols, expected_revision)) => {
                            let backend = Arc::clone(&backend);
                            let tx = tx.clone();
                            std::thread::spawn(move || {
                                let command = BackendCommand::SaveLabUniverse {
                                    strategy: strategy.clone(),
                                    symbols,
                                    expected_revision,
                                };
                                let (saved, error, revision, acknowledged) =
                                    match SharedBackend::lock_send(&backend, command) {
                                        Ok(BackendResponse::LabUniverse { data }) => {
                                            let ok = data
                                                .get("state")
                                                .and_then(|v| v.as_str())
                                                == Some("saved");
                                            let err = data
                                                .get("error")
                                                .and_then(|v| v.as_str())
                                                .unwrap_or("")
                                                .to_string();
                                            let revision = data.get("revision").and_then(|v| v.as_u64());
                                            let symbols = data
                                                .get("symbols")
                                                .and_then(|v| v.as_array())
                                                .map(|arr| {
                                                    arr.iter()
                                                        .filter_map(|s| s.as_str().map(str::to_string))
                                                        .collect()
                                                })
                                                .unwrap_or_default();
                                            (ok, err, revision, symbols)
                                        }
                                        Ok(other) => (
                                            false,
                                            format!("unexpected universe response ({other:?})"),
                                            None,
                                            Vec::new(),
                                        ),
                                        Err(err) => (
                                            false,
                                            format!("universe save failed: {err}"),
                                            None,
                                            Vec::new(),
                                        ),
                                    };
                                let _ = tx.send(FetchResult::LabUniverse(
                                    strategy,
                                    saved,
                                    error,
                                    revision,
                                    acknowledged,
                                ));
                            });
                        }
                        None => eprintln!("lab: ignoring malformed universe action: {raw}"),
                    }
                }

                // LIVE is HOST-MODE: the buttons queue an action and the
                // backend owns the transition. Drain them here and forward
                // each on a worker thread — a blocking round-trip on the UI
                // thread would freeze the window, and dropping them would make
                // every LIVE control a silent no-op.
                if let Some((rx, command_tx)) = remote_rx.as_ref() {
                    use vayren_shell::remote_live::{
                        apply_remote_sections, apply_remote_snapshot_outcome, mark_link,
                        push_remote_event, RemoteUiUpdate,
                    };
                    let sync_broker_view = |secs: &mut serde_json::Value,
                                                prev: Option<&serde_json::Value>| {
                        sync_remote_broker_to_local(
                            secs,
                            prev,
                            &broker_guard_timer,
                            &synced_broker_timer,
                            |inst_id, bs| {
                                let id = dl_seq_timer.fetch_add(1, Ordering::SeqCst) + 1;
                                spawn_fetch(
                                    &backend,
                                    &tx,
                                    BackendCommand::SyncBrokerSession {
                                        gateway_instance_id: inst_id,
                                        session: bs,
                                    },
                                    move |data| FetchResult::Download(id, false, data),
                                );
                            },
                        );
                    };
                    let mut dirty = false;
                    for update in rx.try_iter() {
                        match update {
                            RemoteUiUpdate::Role { role } => {
                                vayren_shell::remote_live::apply_role(
                                    &mut live_state.borrow_mut(),
                                    &role,
                                );
                                dirty = true;
                            }
                            RemoteUiUpdate::WelcomeMeta {
                                gateway_instance_id,
                                gateway_pid,
                            } => {
                                restart_sm_timer.borrow_mut().observe_gateway_identity(
                                    &gateway_instance_id,
                                    gateway_pid,
                                    Instant::now(),
                                );
                            }
                            RemoteUiUpdate::Snapshot {
                                mut sections,
                                resync,
                                stale,
                                stale_reason,
                                ..
                            } => {
                                if resync {
                                    println!("Remote resync: replacing state with fresh snapshot");
                                }
                                if !stale {
                                    let prev_sec = latest_sec_timer.borrow().clone();
                                    sync_broker_view(&mut sections, prev_sec.as_ref());
                                }
                                *latest_sec_timer.borrow_mut() = Some(sections.clone());
                                apply_remote_snapshot_header_ui(
                                    &ui,
                                    &mut live_state.borrow_mut(),
                                    &sections,
                                    stale,
                                );
                                apply_remote_snapshot_outcome(
                                    &mut live_state.borrow_mut(),
                                    &sections,
                                    resync,
                                    stale,
                                    stale_reason.as_deref(),
                                );
                                sync_broker_ui_selected(
                                    &ui,
                                    &sections,
                                    &timer_broker_form,
                                    sel_remote_timer.borrow().as_deref(),
                                    stale,
                                );
                                observe_auth_watchdog(
                                    &sections,
                                    stale,
                                    sel_remote_timer.borrow().as_deref(),
                                    &auth_stuck_timer,
                                    &ui,
                                    command_tx,
                                );
                                let prev_phase = restart_sm_timer.borrow().phase;
                                let directive = restart_sm_timer
                                    .borrow_mut()
                                    .on_fresh_snapshot(&sections, stale, Instant::now());
                                if restart_sm_timer.borrow().is_busy()
                                    || restart_sm_timer.borrow().phase != prev_phase
                                {
                                    sync_restart_sm_ui(&ui, &restart_sm_timer.borrow());
                                }
                                if matches!(
                                    directive,
                                    vayren_shell::restart_state::RestartDirective::SendHealthVerify
                                ) {
                                    let _ = command_tx.send(vayren_shell::remote_live::RemoteCommand {
                                        action: "server_op".to_string(),
                                        params: serde_json::json!({ "op": "health" }),
                                    });
                                } else if !stale
                                    && !restart_sm_timer.borrow().is_busy()
                                    && !*init_health_timer.borrow()
                                {
                                    *init_health_timer.borrow_mut() = true;
                                    *silent_health_timer.borrow_mut() = true;
                                    let _ = command_tx.send(vayren_shell::remote_live::RemoteCommand {
                                        action: "server_op".to_string(),
                                        params: serde_json::json!({ "op": "health" }),
                                    });
                                }
                                dirty = true;
                            }
                            RemoteUiUpdate::StateUpdate { mut sections } => {
                                let prev_sec = latest_sec_timer.borrow().clone();
                                sync_broker_view(&mut sections, prev_sec.as_ref());
                                *latest_sec_timer.borrow_mut() = Some(sections.clone());
                                apply_remote_snapshot_header_ui(
                                    &ui,
                                    &mut live_state.borrow_mut(),
                                    &sections,
                                    false,
                                );
                                {
                                    let mut st = live_state.borrow_mut();
                                    st.snapshot_stale = false;
                                    st.snapshot_stale_reason.clear();
                                    apply_remote_sections(&mut st, &sections, false);
                                }
                                sync_broker_ui_selected(
                                    &ui,
                                    &sections,
                                    &timer_broker_form,
                                    sel_remote_timer.borrow().as_deref(),
                                    false,
                                );
                                observe_auth_watchdog(
                                    &sections,
                                    false,
                                    sel_remote_timer.borrow().as_deref(),
                                    &auth_stuck_timer,
                                    &ui,
                                    command_tx,
                                );
                                dirty = true;
                            }
                            RemoteUiUpdate::StreamEvent { name, payload } => {
                                push_remote_event(&mut live_state.borrow_mut(), &name, &payload);
                                dirty = true;
                            }
                            RemoteUiUpdate::Link {
                                label,
                                detail,
                                reconnects,
                            } => {
                                eprintln!("remote UI: link {label} ({detail})");
                                if label == "OFFLINE" || label == "ERROR" {
                                    *silent_health_timer.borrow_mut() = false;
                                    *auth_stuck_timer.borrow_mut() = None;
                                    // Historical Download must never sit on a
                                    // silent no-op when the gateway is down.
                                    {
                                        let mut market = market_state.borrow_mut();
                                        market.download.plan.error = format!("EC2 connection {label}");
                                        if market.download.status.mode == "pending" {
                                            market.download.status.mode = "failed".to_string();
                                        }
                                    }
                                    shell::apply_market(&ui, &market_state.borrow());
                                }
                                {
                                    let mut st = live_state.borrow_mut();
                                    mark_link(&mut st, &label, &detail, reconnects);
                                    apply_remote_link_header_ui(&ui, &mut st, &label);
                                }
                                mark_remote_broker_link_state(&ui, &label);
                                let directive = {
                                    let mut sm = restart_sm_timer.borrow_mut();
                                    let d = sm.on_link_update(&label, Instant::now());
                                    if sm.is_busy() || sm.phase.is_terminal() {
                                        sync_restart_sm_ui(&ui, &sm);
                                    }
                                    d
                                };
                                if matches!(
                                    directive,
                                    vayren_shell::restart_state::RestartDirective::SendHealthVerify
                                ) {
                                    let _ = command_tx.send(vayren_shell::remote_live::RemoteCommand {
                                        action: "server_op".to_string(),
                                        params: serde_json::json!({ "op": "health" }),
                                    });
                                }
                                dirty = true;
                            }
                            RemoteUiUpdate::CommandUnknown { actions } => {
                                let filtered: Vec<String> = if restart_sm_timer.borrow().is_busy() {
                                    actions
                                        .into_iter()
                                        .filter(|a| a != "server_op")
                                        .collect()
                                } else {
                                    actions
                                };
                                if !filtered.is_empty() {
                                    handle_remote_command_unknown_ui(
                                        &ui,
                                        &mut live_state.borrow_mut(),
                                        &server_op_timer_pending,
                                        &filtered,
                                    );
                                }
                                dirty = true;
                            }
                            RemoteUiUpdate::Heartbeat { rtt_ms, timestamp } => {
                                if let Some(ms) = rtt_ms {
                                    live_state.borrow_mut().gateway.latency_ms = Some(ms);
                                }
                                live_state.borrow_mut().gateway.last_heartbeat = timestamp;
                                dirty = true;
                            }
                            RemoteUiUpdate::CommandAccepted { action, payload } => {
                                // Immediate gateway ack: the click is visibly
                                // in flight before the backend build finishes.
                                let _ = &payload;
                                apply_lifecycle_accepted(&mut live_state.borrow_mut(), &action);
                                dirty = true;
                            }
                            RemoteUiUpdate::CommandProgress { action, payload } => {
                                // One backend stage at a time; strictly
                                // correlated to the pending lifecycle action.
                                apply_lifecycle_progress(
                                    &mut live_state.borrow_mut(),
                                    &action,
                                    &payload,
                                );
                                // A live venue call keeps pushing the deadline
                                // forward: silence, not elapsed wall time, is
                                // the signal that the gateway is unhealthy.
                                if action == "server_op" {
                                    if let Ok(mut pending) = server_op_timer_pending.lock() {
                                        if pending.is_some() {
                                            *pending = Some(Instant::now());
                                        }
                                    }
                                }
                                if action_is_broker_command(&action) {
                                    if let Ok(mut pending) = BROKER_PENDING.lock() {
                                        if pending.is_some() {
                                            *pending = Some(Instant::now());
                                        }
                                    }
                                }
                                dirty = true;
                            }
                            RemoteUiUpdate::CommandAck {
                                action,
                                ok,
                                detail,
                                payload,
                            } => {
                                // The gateway's verdict on a control command.
                                if action == "server_op" {
                                    let op = payload
                                        .get("op")
                                        .and_then(|v| v.as_str())
                                        .unwrap_or("");
                                    if op == "restart" {
                                        if let Ok(mut lock) = server_op_timer_pending.lock() {
                                            *lock = None;
                                        }
                                        let mut sm = restart_sm_timer.borrow_mut();
                                        sm.on_restart_ack(ok, &detail, &payload, Instant::now());
                                        sync_restart_sm_ui(&ui, &sm);
                                    } else if op == "health" {
                                        let was_silent = *silent_health_timer.borrow();
                                        let sm_busy = restart_sm_timer.borrow().is_busy();
                                        let recoverable_timeout = matches!(
                                            restart_sm_timer.borrow().phase,
                                            vayren_shell::restart_state::RestartPhase::RestartTimedOut
                                                | vayren_shell::restart_state::RestartPhase::RestartFailed
                                        );
                                        if sm_busy || (ok && recoverable_timeout) {
                                            if let Ok(mut lock) = server_op_timer_pending.lock() {
                                                *lock = None;
                                            }
                                            if ok {
                                                apply_health_payload_ui(&ui, &payload, false);
                                            }
                                            let mut sm = restart_sm_timer.borrow_mut();
                                            sm.on_health_result(ok, &detail, &payload, Instant::now());
                                            sync_restart_sm_ui(&ui, &sm);
                                        } else if was_silent {
                                            *silent_health_timer.borrow_mut() = false;
                                            if let Ok(mut lock) = server_op_timer_pending.lock() {
                                                *lock = None;
                                            }
                                            ui.set_server_op_busy(false);
                                            if ok {
                                                let prev_fb = ui.get_server_op_feedback().to_string();
                                                let had_old_timeout = prev_fb.contains("Gateway silent")
                                                    || prev_fb.contains("timed out");
                                                if had_old_timeout {
                                                    restart_sm_timer
                                                        .borrow_mut()
                                                        .acknowledge_healthy_gateway(
                                                            &payload,
                                                            Instant::now(),
                                                        );
                                                    ui.set_server_op_history(
                                                        slint::SharedString::from(prev_fb),
                                                    );
                                                }
                                                apply_health_payload_ui(
                                                    &ui,
                                                    &payload,
                                                    had_old_timeout,
                                                );
                                            }
                                        } else {
                                            *silent_health_timer.borrow_mut() = false;
                                            if ok {
                                                let prev_fb = ui.get_server_op_feedback().to_string();
                                                let had_old_timeout = prev_fb.contains("Gateway silent")
                                                    || prev_fb.contains("timed out");
                                                restart_sm_timer
                                                    .borrow_mut()
                                                    .acknowledge_healthy_gateway(
                                                        &payload,
                                                        Instant::now(),
                                                    );
                                                if had_old_timeout {
                                                    ui.set_server_op_history(
                                                        slint::SharedString::from(prev_fb),
                                                    );
                                                } else {
                                                    ui.set_server_op_history(
                                                        slint::SharedString::from(
                                                            restart_sm_timer
                                                                .borrow()
                                                                .history
                                                                .as_str(),
                                                        ),
                                                    );
                                                }
                                            }
                                            apply_server_op_ack(
                                                &ui,
                                                ok,
                                                &detail,
                                                &payload,
                                                &server_op_timer_pending,
                                            );
                                        }
                                    } else {
                                        apply_server_op_ack(
                                            &ui,
                                            ok,
                                            &detail,
                                            &payload,
                                            &server_op_timer_pending,
                                        );
                                    }
                                    live_state.borrow_mut().server_code_status =
                                        ui.get_server_code_status().to_string();
                                }
                                if action == "select_broker" {
                                    ui.set_conn_default_saving(false);
                                    // A refused switch (mid-session, unknown
                                    // broker) must explain itself on the panel.
                                    if !ok {
                                        ui.set_conn_error_message(detail.clone().into());
                                        ui.set_conn_status_message(detail.clone().into());
                                    }
                                }
                                if action_is_broker_command(&action) {
                                    if let Ok(mut pending) = BROKER_PENDING.lock() {
                                        *pending = None;
                                    }
                                }
                                if action == "select_broker"
                                    || action == "connect_broker"
                                    || action == "disconnect_broker"
                                    || action == "safe_disconnect"
                                    || action == "save_broker_credentials"
                                    || action == "broker_status"
                                {
                                    // The gateway's result snapshot carries the
                                    // authoritative broker sections; repaint the
                                    // SYSTEM panel from it (a broker_status
                                    // refresh must actually refresh).
                                    if let Some(mut snapshot) = payload.get("snapshot").cloned() {
                                        if snapshot.is_object() {
                                            let prev_sec = latest_sec_timer.borrow().clone();
                                            sync_broker_view(&mut snapshot, prev_sec.as_ref());
                                            *latest_sec_timer.borrow_mut() = Some(snapshot.clone());
                                            sync_broker_ui_selected(
                                                &ui,
                                                &snapshot,
                                                &timer_broker_form,
                                                sel_remote_timer.borrow().as_deref(),
                                                false,
                                            );
                                        }
                                    }
                                }
                                if action == "safe_disconnect" {
                                    // BLOCKED/FAILED are honest outcomes: the
                                    // broker was deliberately kept connected.
                                    // Keep the pill authoritative: a failed
                                    // disconnect must not claim the venue link
                                    // is down while the same snapshot proves
                                    // the session is still connected.
                                    let still_connected = payload
                                        .get("snapshot")
                                        .map(vayren_shell::remote_live::broker_connected)
                                        .unwrap_or(false);
                                    ui.set_conn_status_message(detail.clone().into());
                                    ui.set_conn_error_message(detail.clone().into());
                                    ui.set_conn_is_failed(!ok && !still_connected);
                                    ui.set_conn_cta_enabled(true);
                                    ui.set_conn_form_enabled(true);
                                }
                                if action == "connect_broker"
                                    || action == "disconnect_broker"
                                    || action == "save_broker_credentials"
                                {
                                    // The gateway forces a resync snapshot that
                                    // repaints the panel from the authoritative
                                    // session; failures also paint here so a
                                    // refused request can never look pending.
                                    ui.set_conn_status_message(detail.clone().into());
                                    if !ok {
                                        ui.set_conn_is_failed(true);
                                        ui.set_conn_error_message(detail.clone().into());
                                        ui.set_conn_pill_label("Connection Failed".into());
                                        ui.set_conn_pill_tone(3);
                                        ui.set_conn_cta_enabled(true);
                                        ui.set_conn_form_enabled(true);
                                    }
                                }
                                apply_lifecycle_ack(
                                    &mut live_state.borrow_mut(),
                                    &action,
                                    ok,
                                    &detail,
                                    &payload,
                                );
                                dirty = true;
                            }
                        }
                    }
                    if dirty {
                        shell::apply_live(&ui, &live_state.borrow());
                    }

                    // Remote control commands: the queue the model produced is
                    // forwarded to the gateway (it owns the authoritative
                    // service), never to the local backend, so a click in
                    // remote mode cannot act on the wrong process.
                    vayren_shell::remote_live::dispatch_pending_actions(
                        &mut live_state.borrow_mut(),
                        &command_tx,
                    );
                }

                // A pending action whose backend never answered must not pin
                // the button in STARTING… for the life of the process.
                if live_state.borrow_mut().expire_pending_action() {
                    next_live_poll = Instant::now();
                    shell::apply_live(&ui, &live_state.borrow());
                }

                // Ordered dispatch (LOCAL mode only — in remote mode the
                // actions were already forwarded to the gateway above, and
                // sending them here too would act on the wrong process).
                // The drain used to spawn ONE THREAD PER
                // action, each contending for the same backend mutex — so
                // `service.configure()` could apply intents in an order
                // different from the operator's. It then became visible
                // WRONG, not merely slow: the seq-guard keeps only the
                // highest id, so if action 2 won the mutex the screen
                // painted action 2's snapshot while the backend's real
                // state was action 1's, until the next poll corrected it.
                // One worker, the queue in order: the last intent the
                // operator made is the last intent the service applies.
                if !is_remote && live_busy == 0 {
                    let batch: Vec<serde_json::Value> = live_state
                        .borrow_mut()
                        .drain_actions()
                        .into_iter()
                        .filter_map(|raw| match serde_json::from_str(&raw) {
                            Ok(value) => Some(value),
                            Err(err) => {
                                eprintln!("Live action is not valid JSON ({err}): {raw}");
                                None
                            }
                        })
                        .collect();
                    if !batch.is_empty() {
                        live_busy = batch.len() as u32;
                        let backend = Arc::clone(&backend);
                        let tx = tx.clone();
                        let base = live_seq.fetch_add(batch.len() as u64, Ordering::SeqCst);
                        std::thread::spawn(move || {
                            for (offset, action) in batch.into_iter().enumerate() {
                                // Ids stay ascending WITH dispatch order, so
                                // the pump's latest-wins guard can no longer
                                // drop the genuinely newest snapshot.
                                let id = base + offset as u64 + 1;
                                let data = match SharedBackend::lock_send(
                                    &backend,
                                    BackendCommand::LiveAction { action },
                                ) {
                                    Ok(BackendResponse::LiveSnapshot { data }) => Some(data),
                                    Ok(other) => {
                                        eprintln!("Live action: unexpected response ({other:?})");
                                        None
                                    }
                                    Err(err) => {
                                        eprintln!("Live action failed: {err}");
                                        None
                                    }
                                };
                                let _ = tx.send(FetchResult::Live(id, data));
                            }
                        });
                    }
                }
                // Periodic LIVE snapshot poll (see `next_live_poll`): keeps
                // fills, P&L, positions, events, quotes and broker edges
                // live while a session runs — and re-reads the broker
                // selection, so SYSTEM connects surface within one tick.
                // LOCAL only: in remote mode the gateway owns LIVE truth, and
                // polling the local idle service would overwrite the screen
                // with a second, contradictory backend.
                if !is_remote
                    && backend.is_ready()
                    && live_busy == 0
                    && std::time::Instant::now() >= next_live_poll
                {
                    let id = live_seq.fetch_add(1, Ordering::SeqCst) + 1;
                    live_busy += 1;
                    let backend = Arc::clone(&backend);
                    let tx = tx.clone();
                    std::thread::spawn(move || {
                        let data = match SharedBackend::lock_send(
                            &backend,
                            BackendCommand::GetLiveSnapshot,
                        ) {
                            Ok(BackendResponse::LiveSnapshot { data }) => Some(data),
                            Ok(other) => {
                                eprintln!("Live poll: unexpected response ({other:?})");
                                None
                            }
                            Err(err) => {
                                eprintln!("Live poll failed: {err}");
                                None
                            }
                        };
                        let _ = tx.send(FetchResult::Live(id, data));
                    });
                    next_live_poll = std::time::Instant::now() + std::time::Duration::from_secs(1);
                }
                // (Re)register the delta-push sink every tick: idempotent,
                // and survives backend respawns (Retry swaps the handle).
                if backend.is_ready() {
                    backend.set_push_sink(push_tx.clone());
                }
                if ui.get_active_screen() == ShellScreen::Chart
                    && backend.is_ready()
                    && market_delta_busy == 0
                    && std::time::Instant::now() >= next_market_delta_poll
                {
                    let (sym, tf, live_active, dragging) = {
                        let st = market_state.borrow();
                        (
                            st.selected_symbol.clone(),
                            st.timeframe.clone(),
                            st.live_is_active,
                            st.drag_origin.is_some() || st.price_drag_active,
                        )
                    };
                    if !sym.is_empty() && !dragging {
                        let id = delta_seq.fetch_add(1, Ordering::SeqCst) + 1;
                        market_delta_busy += 1;
                        let target_tf = if tf.is_empty() {
                            "15m".to_string()
                        } else {
                            tf
                        };
                        spawn_fetch(
                            &backend,
                            &tx,
                            BackendCommand::GetMarketDelta {
                                symbol: sym,
                                timeframe: target_tf,
                            },
                            move |data| FetchResult::MarketDelta(id, data),
                        );
                    }
                    // Push-driven live path: when unsolicited delta pushes
                    // are flowing the poll is only a 1s safety resync.
                    let push_fresh = last_delta_push
                        .lock()
                        .ok()
                        .and_then(|slot| *slot)
                        .map(|t| t.elapsed() < std::time::Duration::from_secs(2))
                        .unwrap_or(false);
                    let cadence_ms = if push_fresh {
                        1000
                    } else if live_active {
                        250
                    } else {
                        1000
                    };
                    next_market_delta_poll =
                        std::time::Instant::now() + std::time::Duration::from_millis(cadence_ms);
                }
                // Refresh Download UI once background coverage scan completes.
                if backend.is_ready()
                    && !dl_poll_active_timer.load(Ordering::SeqCst)
                    && std::time::Instant::now() >= next_dl_cov_poll
                {
                    let dl_needs_cov = {
                        let st = market_state.borrow();
                        st.download.open && st.download.coverage_loading
                    };
                    if dl_needs_cov {
                        let poll_id = dl_seq_timer.fetch_add(1, Ordering::SeqCst) + 1;
                        spawn_fetch(
                            &backend,
                            &tx,
                            BackendCommand::GetDownloadSnapshot,
                            move |data| FetchResult::Download(poll_id, true, data),
                        );
                    }
                    next_dl_cov_poll =
                        std::time::Instant::now() + std::time::Duration::from_millis(500);
                }
                let mut latest_market: Option<(MarketFetchMeta, Option<serde_json::Value>)> = None;
                let mut latest_market_delta: Option<(u64, Option<serde_json::Value>)> = None;
                let mut latest_recovery_health: Option<(u64, bool, Option<serde_json::Value>)> = None;
                let mut latest_download: Option<(u64, bool, Option<serde_json::Value>)> = None;
                let mut latest_market_viewport: Option<(MarketFetchMeta, Option<serde_json::Value>)> =
                    None;
                let mut saw_viewport_reply = false;
                let mut older_bars_replies: Vec<(MarketFetchMeta, Option<serde_json::Value>)> =
                    Vec::new();
                // Set by the last full snapshot. A viewport reply carrying a
                // different revision means bars changed and overlays must not
                // be applied until a fresh full snapshot arrives.
                let mut current_bars_revision = String::new();
                let mut latest_lab_select: Option<(u64, Option<serde_json::Value>)> = None;
                let mut latest_lab_run: Option<(u64, Option<serde_json::Value>)> = None;
                let mut latest_lab_coverage: Option<(u64, String, Option<serde_json::Value>)> = None;
                let mut latest_lab_compile: Option<(u64, Option<serde_json::Value>)> = None;
                let mut latest_lab_trade_bars: Option<(
                    u64,
                    vayren_domain::ForensicSliceKey,
                    Option<serde_json::Value>,
                )> = None;
                let mut latest_portfolio: Option<(u64, Option<serde_json::Value>)> = None;
                let mut latest_portfolio_trade_bars: Option<(
                    u64,
                    vayren_domain::ForensicSliceKey,
                    Option<serde_json::Value>,
                )> = None;
                // Every universe reply applies (none may be coalesced away: each
                // one is a distinct save outcome for its own strategy).
                let mut lab_universe_results: Vec<(String, bool, String, Option<u64>, Vec<String>)> =
                    Vec::new();
                let mut latest_system: Option<Option<serde_json::Value>> = None;
                // The gateway link, if any, owns the broker panel's facts.
                let has_gateway_link = remote_rx.is_some();
                // Latest-wins coalesce: one tick applies at most ONE progress
                // event (the newest in this batch) instead of repainting per
                // arrival, so a burst never floods the UI thread.
                let mut latest_progress: Option<(u64, serde_json::Value)> = None;

                for result in fetch_rx.try_iter() {
                    match result {
                        FetchResult::StartupBanner(gen, update) => {
                            if gen == startup_gen_timer.load(Ordering::SeqCst) {
                                let mut banner = startup_banner_timer.borrow_mut();
                                let changed = match update {
                                    Ok(Some(msg)) => banner.apply_step(gen, msg),
                                    Ok(None) => banner.apply_ready(gen),
                                    Err(err) => banner.apply_error(gen, err),
                                };
                                if changed {
                                    startup::apply_startup_banner(&ui, &banner);
                                }
                            }
                        }
                        FetchResult::StartupMarket(gen, data) => {
                            if gen == startup_gen_timer.load(Ordering::SeqCst) {
                                if let Some(rev) =
                                    data.get("bars_revision").and_then(|v| v.as_str())
                                {
                                    current_bars_revision = rev.to_string();
                                }
                                let (needs_fallback, sync_wire) = {
                                    let mut ms = market_state.borrow_mut();
                                    market::apply_snapshot_json(&mut ms, &data);
                                    let selected_hint = if ms.selected_symbol.is_empty() {
                                        saved_ui_timer.selected_symbol.clone()
                                    } else {
                                        Some(ms.selected_symbol.clone())
                                    };
                                    ms.restore_watchlist_settings(
                                        saved_ui_timer
                                            .watchlists
                                            .iter()
                                            .map(|w| (w.name.clone(), w.symbols.clone()))
                                            .collect(),
                                        saved_ui_timer.active_watchlist.clone(),
                                        selected_hint,
                                        saved_ui_timer.pinned_symbols.clone(),
                                    );
                                    if let Some(chart) = saved_ui_timer.market_chart.as_ref() {
                                        if let Some(mode) = chart.scale_mode.as_deref() {
                                            ms.scale_mode = match mode {
                                                "percent" => market::ChartScaleMode::Percent,
                                                "log" => market::ChartScaleMode::Logarithmic,
                                                _ => market::ChartScaleMode::Regular,
                                            };
                                        }
                                        if let Some(panel) = chart.panel_visible {
                                            ms.panel_visible = panel;
                                        }
                                        if let Some(viewport) = chart.viewport.as_ref() {
                                            // Keep saved zoom width (`count`), always open on live edge (`follow_latest = true`)
                                            // so stale historical pan offsets never hide today's live candle on launch.
                                            let initial_first = ms.first;
                                            ms.restore_viewport(
                                                initial_first,
                                                viewport.count,
                                                true,
                                            );
                                        }
                                    }
                                    ms.sync_download_from_market(true);
                                    let fallback = if explicit_symbol_empty
                                        && ms.bars.is_empty()
                                        && !ms.symbols.is_empty()
                                    {
                                        let cand = ms
                                            .listed_symbols()
                                            .into_iter()
                                            .find(|row| {
                                                ms.symbols.iter().any(|u| u.symbol == row.symbol)
                                            })
                                            .map(|row| row.symbol)
                                            .unwrap_or_else(|| ms.symbols[0].symbol.clone());
                                        (!cand.is_empty() && cand != ms.selected_symbol)
                                            .then_some(cand)
                                    } else {
                                        None
                                    };
                                    let wire = ms.download_watchlist_sync_wire();
                                    (fallback, wire)
                                };
                                shell::apply_market(&ui, &market_state.borrow());
                                {
                                    let st = market_state.borrow();
                                    if st.has_strategy_indicators() && !st.bars.is_empty() {
                                        let first = st.first_floor();
                                        let count = st.window_size().max(1);
                                        drop(st);
                                        dispatch_viewport_timer(first, count);
                                    }
                                }
                                let dl_id = dl_seq_timer.fetch_add(1, Ordering::SeqCst) + 1;
                                let _ = dl_wire_timer.send((dl_id, sync_wire));
                                if let Some(fallback) = needs_fallback {
                                    reload_market(Some(fallback), snapshot_tf_timer.clone());
                                }
                            }
                        }
                        FetchResult::StartupLab(gen, data) => {
                            if gen == startup_gen_timer.load(Ordering::SeqCst) {
                                lab::apply_snapshot_json(&mut lab_state.borrow_mut(), &data);
                                shell::apply_lab(&ui, &lab_state.borrow());
                            }
                        }
                        FetchResult::StartupPortfolio(gen, data) => {
                            if gen == startup_gen_timer.load(Ordering::SeqCst) {
                                let snapshot = portfolio::PortfolioSnapshot::from_json(&data);
                                {
                                    let mut ps = portfolio_state.borrow_mut();
                                    ps.snapshot = snapshot;
                                    if let Some(afml) = data.get("afml") {
                                        ps.afml.apply_json(afml);
                                    }
                                }
                                shell::apply_portfolio(&ui, &portfolio_state.borrow());
                            }
                        }
                        FetchResult::StartupResearch(gen, data) => {
                            if gen == startup_gen_timer.load(Ordering::SeqCst)
                                && !has_env_research_bundle
                            {
                                research_state.borrow_mut().apply_host_snapshot(&data);
                                shell::apply_research(&ui, &research_state.borrow());
                            }
                        }
                        FetchResult::StartupLive(gen, data) => {
                            if gen == startup_gen_timer.load(Ordering::SeqCst) && !is_remote {
                                live_state.borrow_mut().apply_snapshot(&data);
                                shell::apply_live(&ui, &live_state.borrow());
                            }
                        }
                        FetchResult::Market(meta, data) => {
                            if data
                                .as_ref()
                                .and_then(|v| v.get("cancelled"))
                                .and_then(|v| v.as_bool())
                                == Some(true)
                            {
                                continue;
                            }
                            let (current_symbol, current_timeframe) = {
                                let st = market_state.borrow();
                                (st.selected_symbol.clone(), st.timeframe.clone())
                            };
                            let accepted = market_reply_context_matches(
                                &data,
                                &meta,
                                &current_symbol,
                                &current_timeframe,
                            );
                            market::chart_trace(format!(
                                "response type=market id={} gen={} req_sym={:?} req_tf={:?} \
                                 current_sym={current_symbol} current_tf={current_timeframe} \
                                 context_ok={accepted} revision={:?}",
                                meta.id,
                                meta.generation,
                                meta.symbol,
                                meta.timeframe,
                                data.as_ref()
                                    .and_then(|v| v.get("bars_revision"))
                                    .and_then(|v| v.as_str())
                                    .unwrap_or("")
                            ));
                            if accepted
                                && meta.id > last_market
                                && latest_market
                                    .as_ref()
                                    .map_or(true, |(prev, _)| meta.id > prev.id)
                            {
                                latest_market = Some((meta, data));
                            }
                        }
                        FetchResult::MarketDelta(id, data) => {
                            market_delta_busy = market_delta_busy.saturating_sub(1);
                            if id > last_market_delta
                                && latest_market_delta
                                    .as_ref()
                                    .map_or(true, |(prev_id, _)| id > *prev_id)
                            {
                                latest_market_delta = Some((id, data));
                            }
                        }
                        FetchResult::RecoveryHealth(id, is_run, data) => {
                            if id > last_recovery_health
                                && latest_recovery_health
                                    .as_ref()
                                    .map_or(true, |(prev_id, _, _)| id > *prev_id)
                            {
                                latest_recovery_health = Some((id, is_run, data));
                            }
                        }
                        FetchResult::MarketViewport(meta, data) => {
                            saw_viewport_reply = true;
                            let current_generation = viewport_generation.load(Ordering::SeqCst);
                            market::chart_trace(format!(
                                "response type=viewport id={} gen={} current_gen={current_generation} \
                                 req_sym={:?} req_tf={:?} revision={:?}",
                                meta.id,
                                meta.generation,
                                meta.symbol,
                                meta.timeframe,
                                data.as_ref()
                                    .and_then(|v| v.get("bars_revision"))
                                    .and_then(|v| v.as_str())
                                    .unwrap_or("")
                            ));
                            if meta.generation < current_generation {
                                market::chart_trace("viewport response DROPPED stale generation");
                                continue; // a newer gesture already superseded it
                            }
                            let (current_symbol, current_timeframe) = {
                                let st = market_state.borrow();
                                (st.selected_symbol.clone(), st.timeframe.clone())
                            };
                            let accepted = market_reply_context_matches(
                                &data,
                                &meta,
                                &current_symbol,
                                &current_timeframe,
                            );
                            if accepted
                                && meta.id > last_market_viewport
                                && latest_market_viewport
                                    .as_ref()
                                    .map_or(true, |(prev, _)| meta.id > prev.id)
                            {
                                latest_market_viewport = Some((meta, data));
                            }
                        }
                        FetchResult::OlderBars(meta, data) => {
                            if meta.generation == older_generation.load(Ordering::SeqCst) {
                                older_bars_replies.push((meta, data));
                            }
                        }
                        FetchResult::Download(id, is_poll, data) => {
                            let barrier = dl_barrier_timer.load(Ordering::SeqCst);
                            let busy_in_payload = data
                                .as_ref()
                                .and_then(|v| v.get("busy"))
                                .and_then(|v| v.as_bool())
                                .unwrap_or(false);
                            if id < barrier && (is_poll || !busy_in_payload) {
                                continue;
                            }
                            if is_poll {
                                if id > last_download
                                    && latest_download.as_ref().map_or(
                                        true,
                                        |(prev_id, prev_poll, _)| *prev_poll && id > *prev_id,
                                    )
                                {
                                    latest_download = Some((id, true, data));
                                }
                            } else if id > last_download_action
                                && latest_download.as_ref().map_or(
                                    true,
                                    |(prev_id, prev_poll, _)| *prev_poll || id > *prev_id,
                                )
                            {
                                last_download_action = id;
                                latest_download = Some((id, false, data));
                            }
                        }
                        FetchResult::DownloadProgress(_id, event) => {
                            let kind = event.get("kind").and_then(|v| v.as_str()).unwrap_or("");
                            if kind == "log" {
                                if let Some(line) = event.get("line").and_then(|v| v.as_str()) {
                                    let mut state = market_state.borrow_mut();
                                    state.download.log.push(line.to_string());
                                    if state.download.log.len() > 200 {
                                        state.download.log.remove(0);
                                    }
                                    if state.download.log_expanded || state.download.status.error_details_shown {
                                        drop(state);
                                        shell::apply_market_download(&ui, &market_state.borrow());
                                    }
                                }
                            } else if kind == "progress" {
                                let mut state = market_state.borrow_mut();
                                let dl = &mut state.download;
                                let ev_jid = event.get("job_id").and_then(|v| v.as_u64()).unwrap_or(0);
                                if ev_jid > 0 && dl.job_id > 0 && ev_jid < dl.job_id {
                                    continue;
                                }
                                if let Some(ack) = event.get("cancel_acknowledged").and_then(|v| v.as_bool()) {
                                    if ack {
                                        dl.status.cancel_acknowledged = true;
                                        dl.cancel_pending = false;
                                        dl.cancel_timed_out = false;
                                    }
                                }
                                if !dl.cancel_pending {
                                    if let Some(rs) = event.get("run_state").and_then(|v| v.as_str()) {
                                        if !rs.is_empty() {
                                            dl.status.run_state = rs.to_string();
                                        }
                                    }
                                    if let Some(pl) = event.get("phase_label").and_then(|v| v.as_str()) {
                                        if !pl.is_empty() {
                                            dl.status.phase_label = pl.to_string();
                                        }
                                    }
                                } else if dl.status.cancel_acknowledged {
                                    if let Some(pl) = event.get("phase_label").and_then(|v| v.as_str()) {
                                        if !pl.is_empty() {
                                            dl.status.phase_label = pl.to_string();
                                        }
                                    }
                                }
                                if let Some(note) = event.get("progress_note").and_then(|v| v.as_str()) {
                                    if !note.is_empty() {
                                        dl.status.progress_note = note.to_string();
                                    }
                                }
                                if let Some(rl) = event.get("rate_limit_status").and_then(|v| v.as_str()) {
                                    if !rl.is_empty() {
                                        dl.status.rate_limit_status = rl.to_string();
                                    }
                                }
                                if let Some(sym) = event.get("symbol").and_then(|v| v.as_str()) {
                                    dl.status.symbol = sym.to_string();
                                }
                                if let Some(pct) = event.get("overall_pct").and_then(|v| v.as_f64()).or_else(|| event.get("pct").and_then(|v| v.as_f64())) {
                                    dl.status.overall_pct = pct.clamp(0.0, 95.0);
                                    dl.status.progress_pct = pct.clamp(0.0, 95.0);
                                }
                                if let Some(cpct) = event.get("chunk_pct").and_then(|v| v.as_f64()) {
                                    dl.status.chunk_pct = cpct;
                                }
                                if let Some(eta) = event.get("eta").and_then(|v| v.as_str()) {
                                    dl.eta_text = eta.to_string();
                                }
                                if let Some(req) = event.get("requested_count").and_then(|v| v.as_i64()) {
                                    dl.requested_count = req as i32;
                                }
                                if let Some(ver) = event.get("verified_count").and_then(|v| v.as_i64()) {
                                    dl.verified_count = ver as i32;
                                }
                                if let Some(rem) = event.get("remaining_count").and_then(|v| v.as_i64()) {
                                    dl.remaining_count = rem as i32;
                                }
                                if let Some(fld) = event.get("failed_count").and_then(|v| v.as_i64()) {
                                    dl.status.failed_count = fld as i32;
                                }
                                if let Some(dlr) = event.get("downloaded_rows").and_then(|v| v.as_i64()) {
                                    dl.downloaded_rows = dlr;
                                }
                                if let Some(svr) = event.get("saved_rows").and_then(|v| v.as_i64()) {
                                    dl.saved_rows_count = svr;
                                }
                                drop(state);
                                shell::apply_market_download_progress(&ui, &market_state.borrow().download);
                            }
                        }
                        FetchResult::LabSelect(id, data) => {
                            if id > last_select
                                && latest_lab_select
                                    .as_ref()
                                    .map_or(true, |(prev_id, _)| id > *prev_id)
                            {
                                latest_lab_select = Some((id, data));
                            }
                        }
                        FetchResult::LabUniverse(strategy, saved, error, revision, acknowledged) => {
                            lab_universe_results.push((strategy, saved, error, revision, acknowledged));
                        }
                        FetchResult::LabRun(id, data) => {
                            let expected = run_seq.load(Ordering::SeqCst);
                            if id > last_run
                                && id == expected
                                && latest_lab_run
                                    .as_ref()
                                    .map_or(true, |(prev_id, _)| id > *prev_id)
                            {
                                latest_lab_run = Some((id, data));
                            }
                        }
                        FetchResult::LabTradeBars(id, key, data) => {
                            if id == lab_trade_bars_seq.load(Ordering::SeqCst)
                                && latest_lab_trade_bars
                                    .as_ref()
                                    .map_or(true, |(prev_id, _, _)| id >= *prev_id)
                            {
                                latest_lab_trade_bars = Some((id, key, data));
                            }
                        }
                        FetchResult::Portfolio(id, data) => {
                            if id == portfolio_seq.load(Ordering::SeqCst)
                                && latest_portfolio
                                    .as_ref()
                                    .map_or(true, |(prev_id, _)| id >= *prev_id)
                            {
                                latest_portfolio = Some((id, data));
                            }
                        }
                        FetchResult::PortfolioTradeBars(id, key, data) => {
                            if id == portfolio_trade_bars_seq.load(Ordering::SeqCst)
                                && latest_portfolio_trade_bars
                                    .as_ref()
                                    .map_or(true, |(prev_id, _, _)| id >= *prev_id)
                            {
                                latest_portfolio_trade_bars = Some((id, key, data));
                            }
                        }
                        FetchResult::LabCoverage(id, req_key, data) => {
                            let expected_cov = coverage_seq.load(Ordering::SeqCst);
                            if id == expected_cov
                                && id > last_coverage
                                && latest_lab_coverage
                                    .as_ref()
                                    .map_or(true, |(prev_id, _, _)| id > *prev_id)
                            {
                                latest_lab_coverage = Some((id, req_key, data));
                            }
                        }
                        FetchResult::LabCompile(rev, data) => {
                            if latest_lab_compile
                                .as_ref()
                                .map_or(true, |(prev_rev, _)| rev >= *prev_rev)
                            {
                                latest_lab_compile = Some((rev, data));
                            }
                        }
                        // Progress is coalesced below: keep only the latest per
                        // tick batch. Seq-guard: an event whose run id is not
                        // the currently expected active run (or has already
                        // reached terminal state) is dropped so delayed frames
                        // can never reopen a completed/cancelled/failed popup.
                        FetchResult::LabProgress(id, event) => {
                            let expected = run_seq.load(Ordering::SeqCst);
                            if id != expected || id <= last_run {
                                progress_dropped += 1;
                                eprintln!(
                                    "Lab progress: dropped stale event for run {id} (expected {expected}, last_run {last_run}, {progress_dropped} dropped total)"
                                );
                                continue;
                            }
                            latest_progress = Some((id, event));
                        }
                        // No sequence: every system answer supersedes the
                        // previous one (it IS the latest backend truth), so
                        // the last arrival in this drain wins.
                        FetchResult::System(data) => {
                            latest_system = Some(data);
                        }
                        // The service's own snapshot replaces local state: it
                        // reports what actually happened, so a refused START
                        // comes back as a refusal, not as an optimistic toggle.
                        // Sequenced latest-wins: an answer older than the
                        // newest applied one is stale (a slow poll must not
                        // paint over a fresher action result).
                        FetchResult::Live(id, data) => {
                            live_busy = live_busy.saturating_sub(1);
                            if id > last_live {
                                last_live = id;
                                if let Some(data) = data {
                                    // A refused broker selection arrives as a
                                    // LiveSnapshot `action_note` — surface it
                                    // on the SYSTEM panel too so the switch
                                    // explains itself.
                                    if let Some(note) = data
                                        .get("action_note")
                                        .and_then(|v| v.as_str())
                                        .filter(|s| s.contains("broker selection refused"))
                                    {
                                        ui.set_conn_is_failed(true);
                                        ui.set_conn_error_message(note.into());
                                        ui.set_conn_status_message(note.into());
                                    }
                                    live_state.borrow_mut().apply_snapshot(&data);
                                    shell::apply_live(&ui, &live_state.borrow());
                                }
                            }
                        }
                    }
                }

                if let Some(data) = latest_system {
                    if let Some(data) = data {
                        // Surfaced backend errors must never be swallowed: a
                        // refused broker switch or save failure explains
                        // itself on the panel instead of looking pending.
                        // (Read BEFORE apply_connection, which only paints
                        // Failed-state messages.)
                        let system_note = data
                            .get("selection_error")
                            .and_then(|v| v.as_str())
                            .filter(|s| !s.trim().is_empty())
                            .or_else(|| {
                                data.get("action_note")
                                    .and_then(|v| v.as_str())
                                    .filter(|s| !s.trim().is_empty())
                            })
                            .map(str::to_string);
                        let workspace = BrokerWorkspace::from_json(&data);
                        *current_workspace.borrow_mut() = workspace.clone();
                        // With a gateway link the EC2 session owns this panel;
                        // a local answer may only refresh the view cache, or
                        // it would overwrite the authoritative paint with
                        // this PC's own session facts.
                        if local_system_paints_panel(has_gateway_link) {
                            shell::apply_connection(&ui, &workspace);
                            if let Some(note) = system_note {
                                ui.set_conn_is_failed(true);
                                ui.set_conn_error_message(note.clone().into());
                                ui.set_conn_status_message(note.into());
                            }
                        }
                        // Trigger immediate LIVE tab poll so broker state and capital sync at once
                        next_live_poll = std::time::Instant::now();
                        if !has_gateway_link {
                            let is_conn = workspace.state == ConnectionState::Connected;
                            {
                                let mut ls = live_state.borrow_mut();
                                ls.broker.name = workspace.selected_id.clone();
                                ls.broker.status = if is_conn { "CONNECTED".into() } else { "DISCONNECTED".into() };
                                ls.broker.connected = Some(is_conn);
                                if !is_conn {
                                    ls.broker.reason = workspace.reason.clone();
                                }
                            }
                            shell::apply_live(&ui, &live_state.borrow());
                        }
                        // A fresh SYSTEM snapshot is the answer to a pending
                        // SET AS DEFAULT: whatever it reports (confirmed or
                        // unchanged) is the truth, so the SAVING state ends
                        // here and never depends on an optimistic flag.
                        if ui.get_conn_default_saving() {
                            ui.set_conn_default_saving(false);
                        }
                    }
                }

                if let Some((meta, data)) = latest_market {
                    last_market = meta.id;
                    if let Some(data) = data {
                        let before = {
                            let st = market_state.borrow();
                            (st.first, st.count, st.price_manual)
                        };
                        if let Some(rev) = data.get("bars_revision").and_then(|v| v.as_str()) {
                            current_bars_revision = rev.to_string();
                        }
                        let t0 = std::time::Instant::now();
                        *pending_live_delta.borrow_mut() = None;
                        market::apply_snapshot_json(&mut market_state.borrow_mut(), &data);
                        let t1 = std::time::Instant::now();
                        shell::apply_market(&ui, &market_state.borrow());
                        let t2 = std::time::Instant::now();
                        let (after, needs_overlay, first, count) = {
                            let st = market_state.borrow();
                            let fast_sw = data
                                .get("fast_switch")
                                .and_then(|v| v.as_bool())
                                .unwrap_or(false);
                            (
                                (st.first, st.count, st.price_manual),
                                fast_sw && st.has_strategy_indicators() && !st.bars.is_empty(),
                                st.first_floor(),
                                st.window_size().max(1),
                            )
                        };
                        if needs_overlay {
                            dispatch_viewport_timer(first, count);
                        }
                        market::chart_trace(format!(
                            "apply market id={} before={before:?} after={after:?} \
                             apply_ms={:.3} repaint_ms={:.3}",
                            meta.id,
                            t1.duration_since(t0).as_secs_f64() * 1000.0,
                            t2.duration_since(t1).as_secs_f64() * 1000.0
                        ));
                    }
                }
                if let Some((meta, data)) = latest_market_viewport {
                    let mut applied = false;
                    if meta.id > last_market_viewport
                        && meta.generation >= viewport_generation.load(Ordering::SeqCst)
                    {
                        last_market_viewport = meta.id;
                        if let Some(data) = data {
                            let revision = data
                                .get("bars_revision")
                                .and_then(|v| v.as_str())
                                .unwrap_or("");
                            let (symbol, timeframe) = {
                                let st = market_state.borrow();
                                (st.selected_symbol.clone(), st.timeframe.clone())
                            };
                            let before = {
                                let st = market_state.borrow();
                                (st.first, st.count, st.price_manual)
                            };
                            // An empty revision means "no authoritative full
                            // snapshot yet" (e.g. an honest-empty backend
                            // reply). Treating it as a mismatch would make
                            // every viewport answer trigger another full
                            // snapshot — a refresh loop with no new data.
                            let revision_mismatch = !revision.is_empty()
                                && !current_bars_revision.is_empty()
                                && revision != current_bars_revision;
                            if revision_mismatch {
                                market::chart_trace(format!(
                                    "viewport bars_revision MISMATCH response={revision} \
                                     current={current_bars_revision} -> full reload"
                                ));
                                // Bars changed under this overlay. Never style
                                // stale geometry: ask for the authoritative
                                // full snapshot instead.
                                reload_market(
                                    (!symbol.is_empty()).then_some(symbol),
                                    (!timeframe.is_empty()).then_some(timeframe),
                                );
                            } else {
                                let matches = market_reply_context_matches(
                                    &Some(data.clone()),
                                    &meta,
                                    &symbol,
                                    &timeframe,
                                );
                                // Never let a tail-indexed ViewportUpdate overwrite overlays
                                // after LoadOlderBars prepended older bars ahead of the tail.
                                let vp_bar_count = data
                                    .get("bar_count")
                                    .and_then(|v| v.as_u64())
                                    .map(|v| v as usize);
                                let vp_first_ts = data
                                    .get("first_timestamp")
                                    .and_then(|v| v.as_str())
                                    .unwrap_or("");
                                let basis_mismatch = {
                                    let st = market_state.borrow();
                                    if !vp_first_ts.is_empty() {
                                        st.bars.first().is_some_and(|b| b.time != vp_first_ts)
                                    } else {
                                        vp_bar_count.is_some_and(|n| n > 0 && st.bars.len() > n + 1)
                                    }
                                };
                                if matches && !basis_mismatch {
                                    let t0 = std::time::Instant::now();
                                    market::apply_snapshot_json(
                                        &mut market_state.borrow_mut(),
                                        &data,
                                    );
                                    let t1 = std::time::Instant::now();
                                    shell::apply_market_viewport(&ui, &market_state.borrow());
                                    let t2 = std::time::Instant::now();
                                    let after = {
                                        let st = market_state.borrow();
                                        (st.first, st.count, st.price_manual)
                                    };
                                    market::chart_trace(format!(
                                        "apply viewport id={} gen={} before={before:?} \
                                         after={after:?} apply_ms={:.3} repaint_ms={:.3}",
                                        meta.id,
                                        meta.generation,
                                        t1.duration_since(t0).as_secs_f64() * 1000.0,
                                        t2.duration_since(t1).as_secs_f64() * 1000.0
                                    ));
                                    applied = true;
                                }
                            }
                        } else {
                            // Clear indefinite "Calculating backtest…" when the active
                            // calculation fails or the backend returns an error.
                            let (cur_sym, cur_tf) = {
                                let st = market_state.borrow();
                                (st.selected_symbol.clone(), st.timeframe.clone())
                            };
                            let sym_ok = meta
                                .symbol
                                .as_deref()
                                .map_or(true, |s| s.is_empty() || s.eq_ignore_ascii_case(&cur_sym));
                            let tf_ok = meta
                                .timeframe
                                .as_deref()
                                .map_or(true, |t| t.is_empty() || t.eq_ignore_ascii_case(&cur_tf));
                            if sym_ok && tf_ok {
                                let mut st = market_state.borrow_mut();
                                st.strategy_status.visible = true;
                                st.strategy_status.runtime_status = "STRATEGY_ERROR".to_string();
                                st.strategy_status.last_error =
                                    "Backtest calculation failed".to_string();
                                st.strategy_status.message =
                                    "Backtest calculation failed".to_string();
                                shell::apply_market_viewport(&ui, &st);
                            }
                        }
                    }
                    let _ = applied;
                    // Release the gate after the newest viewport answer is
                    // handled (applied or deliberately rejected); a pending
                    // window then starts immediately.
                    viewport_done();
                } else if saw_viewport_reply {
                    // Stale/superseded or mismatched viewport replies MUST still
                    // release the single-flight gate; otherwise a newer stock's
                    // queued ViewportUpdate stays trapped in `viewport_pending`
                    // forever while the UI shows "Calculating backtest…".
                    market::chart_trace("releasing viewport gate after superseded/rejected reply");
                    viewport_done();
                }
                for (meta, data) in older_bars_replies {
                    if meta.generation != older_generation.load(Ordering::SeqCst) {
                        continue;
                    }
                    older_in_flight.borrow_mut().clear();
                    let Some(payload) = data else {
                        let mut st = market_state.borrow_mut();
                        st.older_loading = false;
                        st.older_error = "History page request failed".to_string();
                        continue;
                    };
                    let rec_err = payload
                        .get("recoverable_error")
                        .and_then(|v| v.as_bool())
                        .unwrap_or(false);
                    if rec_err {
                        let mut st = market_state.borrow_mut();
                        st.older_loading = false;
                        st.older_error = payload
                            .get("error")
                            .and_then(|v| v.as_str())
                            .unwrap_or("Database busy")
                            .to_string();
                        continue;
                    }
                    let sym = payload.get("symbol").and_then(|v| v.as_str()).unwrap_or("");
                    let tf = payload.get("timeframe").and_then(|v| v.as_str()).unwrap_or("");
                    let has_older = payload
                        .get("has_more_bars")
                        .and_then(|v| v.as_bool())
                        .unwrap_or(true);
                    let start_verified = payload
                        .get("history_start_verified")
                        .and_then(|v| v.as_bool())
                        .unwrap_or(false);
                    let start_time = payload
                        .get("history_start_time")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .to_string();
                    let older: Vec<market::MarketBar> = payload
                        .get("bars")
                        .and_then(|v| v.as_array())
                        .map(|arr| {
                            arr.iter()
                                .filter_map(|b| {
                                    let t = b.get("time").and_then(|v| v.as_str())?;
                                    Some(market::MarketBar {
                                        time: t.to_string(),
                                        open: b.get("open").and_then(|v| v.as_f64())?,
                                        high: b.get("high").and_then(|v| v.as_f64())?,
                                        low: b.get("low").and_then(|v| v.as_f64())?,
                                        close: b.get("close").and_then(|v| v.as_f64())?,
                                        volume: b
                                            .get("volume")
                                            .and_then(|v| v.as_f64())
                                            .unwrap_or(0.0),
                                    })
                                })
                                .collect()
                        })
                        .unwrap_or_default();
                    let prev_len = market_state.borrow().bars.len();
                    let shift_opt = market_state.borrow_mut().prepend_older_bars_with_shift(
                        sym,
                        tf,
                        older,
                        has_older,
                        start_verified,
                        start_time,
                    );
                    if let Some(shift) = shift_opt {
                        if shift > 0 {
                            market_state
                                .borrow_mut()
                                .merge_older_overlays(sym, tf, shift, &payload);
                        }
                        let (new_len, should_chain, first, count) = {
                            let st = market_state.borrow();
                            shell::apply_market_viewport(&ui, &st);
                            let nl = st.bars.len();
                            (
                                nl,
                                nl > prev_len && st.first <= 20.0 && st.bars_has_older,
                                st.first_floor(),
                                st.window_size().max(1),
                            )
                        };
                        let _ = new_len;
                        if should_chain {
                            dispatch_viewport_timer(first, count);
                        }
                    }
                }
                if let Some((id, data)) = latest_market_delta {
                    last_market_delta = id;
                    if let Some(data) = data {
                        *pending_live_delta.borrow_mut() = Some(data);
                    }
                }
                let dragging_now = {
                    let st = market_state.borrow();
                    st.drag_origin.is_some() || st.price_drag_active
                };
                if !dragging_now {
                    if let Some(delta) = pending_live_delta.borrow_mut().take() {
                        let outcome = market_state.borrow_mut().apply_live_delta(&delta);
                        if outcome.any_changed {
                            let st = market_state.borrow();
                            shell::apply_market_live_delta(
                                &ui,
                                &st,
                                outcome.bars_changed,
                            );
                            if let Some(ref sym) = outcome.watchlist_changed {
                                shell::apply_market_watchlist_tick(&ui, &st, sym);
                            }
                        }
                        if outcome.closed_arrived {
                            let st = market_state.borrow();
                            if st.has_strategy_indicators() {
                                let first = st.first_floor();
                                let count = st.window_size().max(1);
                                drop(st);
                                dispatch_viewport_timer(first, count);
                            }
                        }
                    }
                }
                if let Some((id, is_run, data)) = latest_recovery_health {
                    last_recovery_health = id;
                    let mut should_reload_bars = false;
                    let mut sym = String::new();
                    let mut tf = String::new();
                    {
                        let mut st = market_state.borrow_mut();
                        st.recovery_health.loading = false;
                        if let Some(ref payload) = data {
                            st.apply_recovery_health_json(payload);
                            if is_run
                                && payload
                                    .get("action_note")
                                    .and_then(|v| v.as_str())
                                    .is_some_and(|note| !note.contains(": +0 written,"))
                            {
                                should_reload_bars = true;
                                sym = st.selected_symbol.clone();
                                tf = st.timeframe.clone();
                            }
                        }
                    }
                    shell::apply_market_recovery_health(&ui, &market_state.borrow());
                    if should_reload_bars {
                        reload_market(
                            (!sym.is_empty()).then_some(sym),
                            (!tf.is_empty()).then_some(tf),
                        );
                    }
                }
                if let Some((id, _is_poll, data)) = latest_download {
                    if id > last_download {
                        last_download = id;
                    }
                    if let Some(data) = data {
                        let mut st = market_state.borrow_mut();
                        let terminal = |s: &str| {
                            matches!(
                                s,
                                "COMPLETED"
                                    | "PARTIAL"
                                    | "PAUSED"
                                    | "FAILED"
                                    | "CANCELLED"
                                    | "COMPLETED_WITH_ERRORS"
                            )
                        };
                        let was_terminal = terminal(st.download.status.run_state.as_str());
                        market_download::apply_download_snapshot(&mut st.download, &data);
                        st.sync_download_from_market(false);
                        // Any terminal outcome may have committed candles
                        // (partial, cancelled, completed-with-errors): refresh
                        // the chart so saved data appears without a restart.
                        // Repeated terminal snapshots never reload twice.
                        let terminal_now = terminal(st.download.status.run_state.as_str());
                        let should_reload = !was_terminal && terminal_now;
                        let symbol = st.selected_symbol.clone();
                        let timeframe = st.timeframe.clone();
                        drop(st);
                        shell::apply_market(&ui, &market_state.borrow());
                        if should_reload {
                            reload_market(
                                (!symbol.is_empty()).then_some(symbol),
                                (!timeframe.is_empty()).then_some(timeframe),
                            );
                        }
                    }
                }
                if let Some((id, data)) = latest_lab_select {
                    last_select = id;
                    if let Some(data) = data {
                        lab::apply_snapshot_json(&mut lab_state.borrow_mut(), &data);
                        shell::apply_lab(&ui, &lab_state.borrow());
                    }
                }
                // Apply coalesced progress strictly BEFORE terminal run results,
                // and skip progress for any run whose terminal LabRun arrived in
                // this same batch or earlier so `done` never reopens the popup.
                if let Some((prog_id, event)) = latest_progress {
                    let expected = run_seq.load(Ordering::SeqCst);
                    let superseded_by_terminal = latest_lab_run
                        .as_ref()
                        .is_some_and(|(run_id, _)| prog_id <= *run_id);
                    if prog_id == expected && prog_id > last_run && !superseded_by_terminal {
                        if lab_state
                            .borrow_mut()
                            .apply_progress_for_run(prog_id, &event)
                        {
                            shell::apply_lab_progress(&ui, &lab_state.borrow());
                        }
                    } else {
                        progress_dropped += 1;
                    }
                }
                if let Some((id, data)) = latest_lab_run {
                    last_run = id;
                    match data {
                        Some(data) => {
                            let mut st = lab_state.borrow_mut();
                            lab::apply_snapshot_json(&mut st, &data);
                            if st.run.is_active() {
                                st.fail_run();
                            }
                            st.terminal_run_id = st.terminal_run_id.max(id);
                            st.clear_progress();
                        }
                        None => {
                            let mut st = lab_state.borrow_mut();
                            st.bind_active_run_id(id);
                            st.fail_run();
                        }
                    }
                    shell::apply_lab(&ui, &lab_state.borrow());
                }
                if let Some((rev, data)) = latest_lab_compile {
                    let err = match data {
                        Some(v) => {
                            let is_valid = v
                                .get("is_valid")
                                .and_then(|x| x.as_bool())
                                .unwrap_or(false);
                            if is_valid {
                                None
                            } else {
                                let syntax = v
                                    .get("syntax_error")
                                    .and_then(|x| x.as_str())
                                    .filter(|s| !s.is_empty());
                                let viol = v
                                    .get("security_violations")
                                    .and_then(|x| x.as_array())
                                    .and_then(|a| a.first())
                                    .and_then(|x| x.as_str())
                                    .filter(|s| !s.is_empty());
                                Some(
                                    syntax
                                        .or(viol)
                                        .unwrap_or("Strategy validation failed")
                                        .to_string(),
                                )
                            }
                        }
                        None => Some("Compile check failed (no backend response)".to_string()),
                    };
                    lab_state.borrow_mut().apply_compile_result(rev, err);
                    shell::apply_lab(&ui, &lab_state.borrow());
                }
                if !lab_universe_results.is_empty() {
                    let mut any_saved = false;
                    let mut coverage_to_probe: Option<shell::LabCoverageRequest> = None;
                    for (strategy, saved, error, revision, acknowledged) in lab_universe_results {
                        if saved {
                            any_saved = true;
                        }
                        let mut st = lab_state.borrow_mut();
                        let prev_cov_key = st.coverage_key();
                        st.apply_universe_ack(
                            &acknowledged,
                            &strategy,
                            saved,
                            &error,
                            revision,
                        );
                        if saved && st.coverage_key() != prev_cov_key {
                            coverage_to_probe = shell::LabCoverageRequest::gather(&st);
                        }
                    }
                    shell::apply_lab(&ui, &lab_state.borrow());
                    if let Some(request) = coverage_to_probe {
                        fetch_coverage_timer(request);
                    }
                    if any_saved && !is_remote {
                        let id = live_seq.fetch_add(1, Ordering::SeqCst) + 1;
                        live_busy += 1;
                        let backend = Arc::clone(&backend);
                        let tx = tx.clone();
                        std::thread::spawn(move || {
                            let data = match SharedBackend::lock_send(
                                &backend,
                                BackendCommand::GetLiveSnapshot,
                            ) {
                                Ok(BackendResponse::LiveSnapshot { data }) => Some(data),
                                Ok(other) => {
                                    eprintln!("Live poll on lab save: unexpected response ({other:?})");
                                    None
                                }
                                Err(err) => {
                                    eprintln!("Live poll on lab save failed: {err}");
                                    None
                                }
                            };
                            let _ = tx.send(FetchResult::Live(id, data));
                        });
                        next_live_poll = std::time::Instant::now() + std::time::Duration::from_secs(1);
                    }
                }
                let parse_forensic_bars_response =
                    |data: Option<serde_json::Value>| -> (
                        Vec<vayren_domain::ForensicBar>,
                        vayren_domain::trade_forensic::ForensicOverlayPayload,
                        Option<String>,
                    ) {
                        match data {
                            Some(payload) if !payload.is_null() => {
                                let err_msg = payload
                                    .get("error")
                                    .and_then(|v| v.as_str())
                                    .filter(|s| !s.is_empty())
                                    .map(str::to_string);
                                let parsed: Vec<vayren_domain::ForensicBar> = payload
                                    .get("bars")
                                    .and_then(|v| v.as_array())
                                    .map(|arr| {
                                        arr.iter()
                                            .filter_map(|b| {
                                                let ts = b
                                                    .get("time")
                                                    .or_else(|| b.get("timestamp"))
                                                    .and_then(|v| v.as_str())?;
                                                Some(vayren_domain::ForensicBar {
                                                    ts: ts.to_string(),
                                                    open: b.get("open").and_then(|v| v.as_f64())?,
                                                    high: b.get("high").and_then(|v| v.as_f64())?,
                                                    low: b.get("low").and_then(|v| v.as_f64())?,
                                                    close: b.get("close").and_then(|v| v.as_f64())?,
                                                    volume: b
                                                        .get("volume")
                                                        .and_then(|v| v.as_f64())
                                                        .unwrap_or(0.0),
                                                })
                                            })
                                            .collect()
                                    })
                                    .unwrap_or_default();
                                let ts_to_idx: std::collections::HashMap<String, i32> = parsed
                                    .iter()
                                    .enumerate()
                                    .map(|(idx, b)| {
                                        (
                                            vayren_domain::trade_forensic::normalize_ts_key(&b.ts),
                                            idx as i32,
                                        )
                                    })
                                    .collect();
                                let resolve_idx =
                                    |row: &serde_json::Value, ts_k: &str, idx_k: &str| -> Option<i32> {
                                        if let Some(raw_ts) = row.get(ts_k).and_then(|v| v.as_str()) {
                                            let nk = vayren_domain::trade_forensic::normalize_ts_key(raw_ts);
                                            if !nk.is_empty() {
                                                if let Some(&i) = ts_to_idx.get(&nk) {
                                                    return Some(i);
                                                }
                                            }
                                        }
                                        let i = row.get(idx_k).and_then(|v| v.as_i64())? as i32;
                                        (i >= 0 && (i as usize) < parsed.len()).then_some(i)
                                    };
                                let sem_of = |row: &serde_json::Value| -> String {
                                    let raw = row
                                        .get("semantic_style")
                                        .and_then(|v| v.as_str())
                                        .filter(|s| !s.is_empty())
                                        .or_else(|| row.get("semantic").and_then(|v| v.as_str()))
                                        .unwrap_or("");
                                    raw.trim().to_ascii_lowercase()
                                };
                                let strategy_markers = payload
                                    .get("strategy_markers")
                                    .and_then(|v| v.as_array())
                                    .map(|arr| {
                                        arr.iter()
                                            .filter_map(|r| {
                                                let bar = resolve_idx(r, "time", "bar")?;
                                                let price = r.get("price").and_then(|v| v.as_f64())?;
                                                if !price.is_finite() {
                                                    return None;
                                                }
                                                Some(vayren_domain::market::StrategyMarker {
                                                    bar,
                                                    price,
                                                    kind: r.get("kind").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                                                    text: r.get("text").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                                                    layer: r.get("layer").and_then(|v| v.as_i64()).unwrap_or(60) as i32,
                                                    order: r.get("order").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                                                    semantic: sem_of(r),
                                                })
                                            })
                                            .collect()
                                    })
                                    .unwrap_or_default();
                                let strategy_rays = payload
                                    .get("strategy_rays")
                                    .and_then(|v| v.as_array())
                                    .map(|arr| {
                                        arr.iter()
                                            .filter_map(|r| {
                                                let start = resolve_idx(r, "time", "start")?;
                                                let price = r.get("price").and_then(|v| v.as_f64())?;
                                                if !price.is_finite() {
                                                    return None;
                                                }
                                                Some(vayren_domain::market::StrategyRay {
                                                    start,
                                                    price,
                                                    cap: r.get("cap").and_then(|v| v.as_i64()).unwrap_or(-1) as i32,
                                                    layer: r.get("layer").and_then(|v| v.as_i64()).unwrap_or(30) as i32,
                                                    order: r.get("order").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                                                    semantic: sem_of(r),
                                                })
                                            })
                                            .collect()
                                    })
                                    .unwrap_or_default();
                                let strategy_lines = payload
                                    .get("strategy_lines")
                                    .and_then(|v| v.as_array())
                                    .map(|arr| {
                                        arr.iter()
                                            .filter_map(|r| {
                                                let start_bar = resolve_idx(r, "start_time", "start_bar")?;
                                                let end_bar = resolve_idx(r, "end_time", "end_bar")
                                                    .unwrap_or(start_bar)
                                                    .max(start_bar);
                                                let start_price = r
                                                    .get("start_price")
                                                    .or_else(|| r.get("price"))
                                                    .and_then(|v| v.as_f64())?;
                                                let end_price = r
                                                    .get("end_price")
                                                    .or_else(|| r.get("price2"))
                                                    .and_then(|v| v.as_f64())
                                                    .unwrap_or(start_price);
                                                if !start_price.is_finite() || !end_price.is_finite() {
                                                    return None;
                                                }
                                                Some(vayren_domain::market::StrategyLine {
                                                    start_bar,
                                                    end_bar,
                                                    start_price,
                                                    end_price,
                                                    layer: r.get("layer").and_then(|v| v.as_i64()).unwrap_or(30) as i32,
                                                    order: r.get("order").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                                                    color: r.get("color").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                                                    wide: r.get("wide").and_then(|v| v.as_bool()).unwrap_or(false),
                                                    owner: r.get("owner").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                                                })
                                            })
                                            .collect()
                                    })
                                    .unwrap_or_default();
                                let strategy_text = payload
                                    .get("strategy_text")
                                    .and_then(|v| v.as_array())
                                    .map(|arr| {
                                        arr.iter()
                                            .filter_map(|r| {
                                                let bar = resolve_idx(r, "time", "bar")?;
                                                let price = r.get("price").and_then(|v| v.as_f64())?;
                                                let text = r.get("text").and_then(|v| v.as_str()).unwrap_or("").to_string();
                                                if !price.is_finite() || text.is_empty() {
                                                    return None;
                                                }
                                                Some(vayren_domain::market::StrategyText {
                                                    bar,
                                                    price,
                                                    text,
                                                    layer: r.get("layer").and_then(|v| v.as_i64()).unwrap_or(70) as i32,
                                                    order: r.get("order").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                                                    color: r.get("color").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                                                    owner: r.get("owner").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                                                })
                                            })
                                            .collect()
                                    })
                                    .unwrap_or_default();
                                let overlays = vayren_domain::trade_forensic::ForensicOverlayPayload {
                                    strategy_markers,
                                    strategy_rays,
                                    strategy_lines,
                                    strategy_text,
                                };
                                (parsed, overlays, err_msg)
                            }
                            _ => (
                                Vec::new(),
                                vayren_domain::trade_forensic::ForensicOverlayPayload::default(),
                                None,
                            ),
                        }
                    };
                if let Some((id, key, data)) = latest_lab_trade_bars {
                    let (bars, overlays, err) = parse_forensic_bars_response(data);
                    if lab_state
                        .borrow_mut()
                        .apply_trade_bars_response_with_overlays(id, key, bars, overlays, err)
                    {
                        shell::apply_lab(&ui, &lab_state.borrow());
                    }
                }
                if let Some((_id, Some(data))) = latest_portfolio {
                    let snapshot = portfolio::PortfolioSnapshot::from_json(&data);
                    {
                        let mut ps = portfolio_state.borrow_mut();
                        ps.snapshot = snapshot;
                        if let Some(afml) = data.get("afml") {
                            ps.afml.apply_json(afml);
                        }
                    }
                    shell::apply_portfolio(&ui, &portfolio_state.borrow());
                }
                if let Some((id, key, data)) = latest_portfolio_trade_bars {
                    let (bars, overlays, err) = parse_forensic_bars_response(data);
                    if portfolio_state
                        .borrow_mut()
                        .afml
                        .apply_trade_bars(id, key, bars, overlays, err)
                    {
                        shell::apply_portfolio_afml(&ui, &portfolio_state.borrow());
                    }
                }
                if let Some((id, req_key, data)) = latest_lab_coverage {
                    last_coverage = id;
                    if let Some(data) = data {
                        // An empty payload means "not measurable" — the strip
                        // stays hidden rather than showing a 0%. Stale replies
                        // from an earlier symbol/timeframe/date selection are
                        // dropped by `apply_coverage_json_for_key`.
                        if !data.is_null()
                            && lab::apply_coverage_json_for_key(
                                &mut lab_state.borrow_mut(),
                                &req_key,
                                &data,
                            )
                        {
                            shell::apply_lab(&ui, &lab_state.borrow());
                        }
                    }
                }

                // Requirement 4: Update the displayed duration every second
                // without making a network request every second.
                // When RUNNING with a valid start epoch, re-render live UI every 1s.
                if std::time::Instant::now() >= next_live_timer_tick {
                    next_live_timer_tick = std::time::Instant::now() + std::time::Duration::from_secs(1);
                    if lab_state.borrow_mut().tick_run_elapsed() {
                        shell::apply_lab_progress(&ui, &lab_state.borrow());
                    }
                    if ui.get_active_screen() == ShellScreen::Chart {
                        shell::apply_market_countdown(&ui, &market_state.borrow());
                    }
                    let st = live_state.borrow();
                    if ui.get_active_screen() == ShellScreen::Live
                        || (st.session == live::SessionStatus::Running
                            && st.start_epoch_secs.is_some())
                    {
                        shell::apply_live_clock_tick(&ui, &st);
                    }
                }
            },
        );
    }
    if remote_command_tx.is_some() {
        // In remote mode, initialize SYSTEM to awaiting-EC2 state rather than
        // painting this PC's local BrokerWorkspace before gateway handshake completes.
        ui.set_conn_pill_label("Connecting…".into());
        ui.set_conn_pill_tone(2);
        ui.set_conn_cta_enabled(false);
        ui.set_conn_status_message("Connecting to EC2 gateway…".into());
        ui.set_conn_session_origin("EC2 gateway · authoritative session".into());
    } else {
        shell::apply_connection(&ui, &current_workspace.borrow());
        ui.set_conn_session_origin("This PC · local session".into());
    }

    // Wire broker connection interactions
    {
        let handle = ui.as_weak();
        let backend = Arc::clone(&backend);
        let tx = fetch_tx.clone();
        let is_remote = remote_command_tx.is_some();
        let sel_remote = selected_remote_broker.clone();
        let latest_sec = latest_remote_sections.clone();
        let form_ref = broker_form.clone();
        let live_ref = live_state.clone();
        ui.on_broker_select_requested(move |id: slint::SharedString| {
            let id_str = id.as_str().to_string();
            println!("Broker detail opened: {}", id_str);
            if is_remote {
                *sel_remote.borrow_mut() = Some(id_str.clone());
                if let (Some(ui), Some(sec)) = (handle.upgrade(), latest_sec.borrow().as_ref()) {
                    let stale = live_ref.borrow().snapshot_stale;
                    sync_broker_ui_selected(&ui, sec, &form_ref, Some(&id_str), stale);
                }
            } else {
                spawn_fetch(
                    &backend,
                    &tx,
                    BackendCommand::GetSystemSnapshot {
                        selected_id: Some(id_str),
                    },
                    FetchResult::System,
                );
            }
        });
    }
    {
        // SET AS DEFAULT — persist the open panel's broker as VAYREN's
        // authoritative default. Reuses the EXISTING authenticated
        // `select_broker` command; it never connects, authenticates, or
        // changes PAPER/LIVE, and it never marks the broker default locally
        // before the backend confirms it.
        let handle = ui.as_weak();
        let backend = Arc::clone(&backend);
        let tx = fetch_tx.clone();
        let command = remote_command_tx.clone();
        ui.on_broker_set_default_requested(move |id: slint::SharedString| {
            let broker_id = id.as_str().to_string();
            if broker_id.is_empty() {
                return;
            }
            println!("SET AS DEFAULT requested: {broker_id}");
            // Guard against a double submit: the UI control is already
            // disabled while pending, this is the belt-and-braces check.
            if let Some(ui) = handle.upgrade() {
                if ui.get_conn_default_saving() {
                    return;
                }
                ui.set_conn_default_saving(true);
            }
            // Remote mode: the gateway owns the authoritative store, so the
            // request goes over the authenticated command channel and the UI
            // only reflects it after the snapshot comes back.
            // Remote mode: EC2 is the ONLY owner of the selection store —
            // send there and return. Never also run the same action against
            // the local backend: that split the stores apart and a refused
            // (mid-session) switch still repainted as if it applied.
            if let Some(ref sender) = command {
                let params = serde_json::json!({ "broker": broker_id });
                if sender
                    .send(vayren_shell::remote_live::RemoteCommand {
                        action: "select_broker".to_string(),
                        params,
                    })
                    .is_err()
                {
                    if let Some(ui) = handle.upgrade() {
                        ui.set_conn_default_saving(false);
                        ui.set_conn_error_message(
                            "Gateway link closed — broker not saved as default".into(),
                        );
                        eprintln!("SET AS DEFAULT: gateway link closed — not saved");
                    }
                }
                return;
            }
            // Local mode only: persist and refresh the snapshot.
            let b_clone = Arc::clone(&backend);
            let tx_clone = tx.clone();
            let b_id = broker_id.clone();
            std::thread::spawn(move || {
                let act_cmd = BackendCommand::LiveAction {
                    action: serde_json::json!({
                        "action": "select_broker",
                        "broker": b_id,
                    }),
                };
                let _ = SharedBackend::lock_send(&b_clone, act_cmd);
                spawn_fetch(
                    &b_clone,
                    &tx_clone,
                    BackendCommand::GetSystemSnapshot { selected_id: None },
                    FetchResult::System,
                );
            });
        });
    }
    wire_server_ops(
        &ui,
        remote_command_tx.clone(),
        server_op_pending.clone(),
        restart_sm.clone(),
        silent_health_inflight.clone(),
    );
    {
        let backend = Arc::clone(&backend);
        let tx = fetch_tx.clone();
        let cmd = remote_command_tx.clone();
        let handle_ref = ui.as_weak();
        let form_state_ref = broker_form.clone();
        let gate_ref = live_state.clone();
        ui.on_broker_refresh_requested(move || {
            println!("Broker refresh requested");
            if let Some(ref sender) = cmd {
                // Remote mode: the gateway owns the session — ask it for a
                // fresh broker_status snapshot. Previously this button did
                // nothing at all in remote mode.
                let broker_id = form_state_ref.borrow().broker_id.clone();
                send_remote_broker_command(
                    &handle_ref,
                    sender,
                    &gate_ref,
                    "broker_status",
                    &broker_id,
                    None,
                    "Refreshing with the EC2 broker session…",
                );
            } else {
                spawn_fetch(
                    &backend,
                    &tx,
                    BackendCommand::GetSystemSnapshot { selected_id: None },
                    FetchResult::System,
                );
            }
        });
    }
    {
        let handle = ui.as_weak();
        let backend = Arc::clone(&backend);
        let cur_ws = current_workspace.clone();
        let fetch_tx = fetch_tx.clone();
        let remote_cmd = remote_command_tx.clone();
        let form_state = broker_form.clone();
        let gate = live_state.clone();
        ui.on_broker_connect_requested(move |v0, v1, v2, v3, v4, v5| {
            // Remote mode: the EC2 gateway owns the authoritative broker
            // session. A local CONNECT would verify this PC's vault token
            // and paint a green that has nothing to do with production, so
            // the request goes over the authenticated command channel and
            // the panel repaints only from the gateway's resync snapshot —
            // never from a local verdict.
            if let Some(ref sender) = remote_cmd {
                // The EC2 snapshot's venue + schema define the target; a
                // local id or an invented venue would send the user's typed
                // credentials to the wrong broker. Empty means "EC2 broker
                // state not loaded yet" — fail closed, never invent one.
                let (broker_id, keys) = {
                    let form = form_state.borrow();
                    if !form.broker_id.is_empty() {
                        (form.broker_id.clone(), form.keys.clone())
                    } else {
                        (String::new(), Vec::new())
                    }
                };
                let values = [
                    v0.as_str().to_string(),
                    v1.as_str().to_string(),
                    v2.as_str().to_string(),
                    v3.as_str().to_string(),
                    v4.as_str().to_string(),
                    v5.as_str().to_string(),
                ];
                let credentials = vayren_shell::remote_live::zip_broker_credentials(&keys, &values);
                // Never silently drop typed values: if the snapshot carried
                // no schema order the values cannot be mapped — fail closed.
                if !broker_id.is_empty() && keys.is_empty() {
                    let typed_any = values.iter().any(|v| !v.replace('•', "").trim().is_empty());
                    if typed_any {
                        if let Some(ui) = handle.upgrade() {
                            ui.set_conn_is_failed(true);
                            ui.set_conn_error_message(
                                "Broker credential schema not loaded — reconnect first.".into(),
                            );
                            ui.set_conn_pill_label("Connection Failed".into());
                            ui.set_conn_pill_tone(3);
                            ui.set_conn_cta_enabled(true);
                            ui.set_conn_form_enabled(true);
                        }
                        return;
                    }
                }
                if remote_retry_guard(&handle, &form_state) {
                    return;
                }
                send_remote_broker_command(
                    &handle,
                    sender,
                    &gate,
                    "connect_broker",
                    &broker_id,
                    Some(credentials),
                    "Authenticating with the EC2 broker session…",
                );
                return;
            }

            // Local mode: target the broker whose fields are on screen.
            let broker_id = cur_ws.borrow().operation_broker_id();
            if broker_id.trim().is_empty() {
                if let Some(ui) = handle.upgrade() {
                    ui.set_conn_is_failed(true);
                    ui.set_conn_error_message(
                        "No broker loaded yet — select a venue first.".into(),
                    );
                    ui.set_conn_pill_label("Connection Failed".into());
                    ui.set_conn_pill_tone(3);
                    ui.set_conn_cta_enabled(true);
                    ui.set_conn_form_enabled(true);
                }
                return;
            }
            let fields = cur_ws.borrow().fields.clone();
            let raw_values = [v0, v1, v2, v3, v4, v5];
            // Sentinel written by apply_connection when a field is saved in the
            // OS vault.  If the user has not changed the field, the sentinel is
            // still there — we must not forward it to the backend, which would
            // overwrite the stored value with literal bullet characters.
            let mut credentials = std::collections::HashMap::new();
            for (i, f) in fields.iter().enumerate() {
                if let Some(v) = raw_values.get(i) {
                    let s = v.as_str().trim();
                    let clean = s.replace('\u{2022}', "").trim().to_string();
                    if !clean.is_empty() {
                        credentials.insert(f.key.clone(), clean);
                    }
                }
            }
            println!(
                "Broker connect requested for '{}' ({} fields entered)",
                broker_id,
                credentials.len()
            );

            // Update UI immediately to Authenticating state so user sees progress instantly.
            // The SAME state goes into `current_workspace` so a concurrent
            // handler/action cannot read the pre-action (connected) state.
            {
                let mut auth_ws = cur_ws.borrow().clone();
                auth_ws.state = vayren_shell::broker_connection::ConnectionState::Authenticating;
                for b in auth_ws.brokers.iter_mut() {
                    if b.id == broker_id {
                        b.connected = false;
                    }
                }
                if let Some(ui) = handle.upgrade() {
                    shell::apply_connection(&ui, &auth_ws);
                }
                *cur_ws.borrow_mut() = auth_ws;
            }

            // Spawn background thread to perform the connection IPC so UI event loop stays fluid
            let handle_bg = handle.clone();
            let backend_bg = Arc::clone(&backend);
            let tx_bg = fetch_tx.clone();
            std::thread::spawn(move || {
                match SharedBackend::lock_send(
                    &backend_bg,
                    BackendCommand::ConnectBroker {
                        broker_id,
                        credentials,
                    },
                ) {
                    Ok(BackendResponse::SystemSnapshot { data }) => {
                        // Hand the snapshot to the UI pump: it owns
                        // `current_workspace` (Rc) and applies the projection.
                        let _ = tx_bg.send(FetchResult::System(Some(data)));
                    }
                    Ok(BackendResponse::Error { data }) => {
                        eprintln!("Broker connect failed: {}", data.message);
                        let msg = data.message.clone();
                        let _ = slint::invoke_from_event_loop(move || {
                            if let Some(ui) = handle_bg.upgrade() {
                                ui.set_conn_is_failed(true);
                                ui.set_conn_error_message(msg.into());
                                ui.set_conn_pill_label("Connection Failed".into());
                                ui.set_conn_pill_tone(3);
                                ui.set_conn_cta_enabled(true);
                                ui.set_conn_form_enabled(true);
                            }
                        });
                    }
                    Ok(_) => {
                        eprintln!("Broker connect: unexpected response");
                        let _ = slint::invoke_from_event_loop(move || {
                            if let Some(ui) = handle_bg.upgrade() {
                                ui.set_conn_is_failed(true);
                                ui.set_conn_error_message(
                                    "Connection failed — unexpected backend response.".into(),
                                );
                                ui.set_conn_pill_label("Connection Failed".into());
                                ui.set_conn_pill_tone(3);
                                ui.set_conn_cta_enabled(true);
                                ui.set_conn_form_enabled(true);
                            }
                        });
                    }
                    Err(err) => {
                        eprintln!("Broker connect IPC error: {err}");
                        let err_str = err.to_string();
                        let _ = slint::invoke_from_event_loop(move || {
                            if let Some(ui) = handle_bg.upgrade() {
                                ui.set_conn_is_failed(true);
                                ui.set_conn_error_message(
                                    format!("Connection IPC error: {err_str}").into(),
                                );
                                ui.set_conn_pill_label("Connection Failed".into());
                                ui.set_conn_pill_tone(3);
                                ui.set_conn_cta_enabled(true);
                                ui.set_conn_form_enabled(true);
                            }
                        });
                    }
                }
            });
        });
    }
    {
        let handle = ui.as_weak();
        let backend = Arc::clone(&backend);
        let cur_ws = current_workspace.clone();
        let fetch_tx = fetch_tx.clone();
        let remote_cmd = remote_command_tx.clone();
        let form_state = broker_form.clone();
        let gate = live_state.clone();
        ui.on_broker_login_requested(move || {
            // Remote mode: retry against the EC2 session with the
            // gateway's stored config — no credential values cross at all.
            if let Some(ref sender) = remote_cmd {
                let broker_id = if !form_state.borrow().broker_id.is_empty() {
                    form_state.borrow().broker_id.clone()
                } else {
                    // No EC2 broker state yet — fail closed, never invent one.
                    String::new()
                };
                if remote_retry_guard(&handle, &form_state) {
                    return;
                }
                send_remote_broker_command(
                    &handle,
                    sender,
                    &gate,
                    "connect_broker",
                    &broker_id,
                    Some(serde_json::Value::Object(serde_json::Map::new())),
                    "Authenticating with the EC2 broker session…",
                );
                return;
            }
            let broker_id = cur_ws.borrow().operation_broker_id();
            if broker_id.trim().is_empty() {
                if let Some(ui) = handle.upgrade() {
                    ui.set_conn_is_failed(true);
                    ui.set_conn_error_message(
                        "No broker loaded yet — select a venue first.".into(),
                    );
                    ui.set_conn_pill_label("Connection Failed".into());
                    ui.set_conn_pill_tone(3);
                    ui.set_conn_cta_enabled(true);
                    ui.set_conn_form_enabled(true);
                }
                return;
            }
            println!("Broker retry requested for '{}'", broker_id);
            {
                let mut auth_ws = cur_ws.borrow().clone();
                auth_ws.state = vayren_shell::broker_connection::ConnectionState::Authenticating;
                if let Some(ui) = handle.upgrade() {
                    shell::apply_connection(&ui, &auth_ws);
                }
                *cur_ws.borrow_mut() = auth_ws;
            }

            let handle_bg = handle.clone();
            let backend_bg = Arc::clone(&backend);
            let tx_bg = fetch_tx.clone();
            std::thread::spawn(move || {
                match SharedBackend::lock_send(
                    &backend_bg,
                    BackendCommand::ConnectBroker {
                        broker_id,
                        credentials: std::collections::HashMap::new(),
                    },
                ) {
                    Ok(BackendResponse::SystemSnapshot { data }) => {
                        let _ = tx_bg.send(FetchResult::System(Some(data)));
                    }
                    Ok(BackendResponse::Error { data }) => {
                        eprintln!("Broker retry failed: {}", data.message);
                        let msg = data.message.clone();
                        let _ = slint::invoke_from_event_loop(move || {
                            if let Some(ui) = handle_bg.upgrade() {
                                ui.set_conn_is_failed(true);
                                ui.set_conn_error_message(msg.into());
                                ui.set_conn_pill_label("Connection Failed".into());
                                ui.set_conn_pill_tone(3);
                                ui.set_conn_cta_enabled(true);
                                ui.set_conn_form_enabled(true);
                            }
                        });
                    }
                    Ok(_) => {
                        eprintln!("Broker retry: unexpected response");
                        let _ = slint::invoke_from_event_loop(move || {
                            if let Some(ui) = handle_bg.upgrade() {
                                ui.set_conn_is_failed(true);
                                ui.set_conn_error_message(
                                    "Retry failed — unexpected backend response.".into(),
                                );
                                ui.set_conn_pill_label("Connection Failed".into());
                                ui.set_conn_pill_tone(3);
                                ui.set_conn_cta_enabled(true);
                                ui.set_conn_form_enabled(true);
                            }
                        });
                    }
                    Err(err) => {
                        eprintln!("Broker retry IPC error: {err}");
                        let err_str = err.to_string();
                        let _ = slint::invoke_from_event_loop(move || {
                            if let Some(ui) = handle_bg.upgrade() {
                                ui.set_conn_is_failed(true);
                                ui.set_conn_error_message(
                                    format!("Connection IPC error: {err_str}").into(),
                                );
                                ui.set_conn_pill_label("Connection Failed".into());
                                ui.set_conn_pill_tone(3);
                                ui.set_conn_cta_enabled(true);
                                ui.set_conn_form_enabled(true);
                            }
                        });
                    }
                }
            });
        });
    }
    {
        let handle = ui.as_weak();
        let backend = Arc::clone(&backend);
        let cur_ws = current_workspace.clone();
        let fetch_tx = fetch_tx.clone();
        let remote_cmd = remote_command_tx.clone();
        let form_state = broker_form.clone();
        let gate = live_state.clone();
        ui.on_broker_disconnect_requested(move || {
            // Remote mode: disconnect the EC2 session, never just the
            // local one — otherwise the panel and LIVE disagree again.
            if let Some(ref sender) = remote_cmd {
                let broker_id = if !form_state.borrow().broker_id.is_empty() {
                    form_state.borrow().broker_id.clone()
                } else {
                    String::new()
                };
                send_remote_broker_command(
                    &handle,
                    sender,
                    &gate,
                    "safe_disconnect",
                    &broker_id,
                    None,
                    "DISCONNECT requested — stopping engine, reconciling exposure, then releasing the broker…",
                );
                return;
            }
            let broker_id = cur_ws.borrow().operation_broker_id();
            if broker_id.trim().is_empty() {
                if let Some(ui) = handle.upgrade() {
                    ui.set_conn_error_message(
                        "No broker loaded yet — nothing to disconnect.".into(),
                    );
                }
                return;
            }
            println!("Broker disconnect requested for '{}'", broker_id);
            let handle_bg = handle.clone();
            let backend_bg = Arc::clone(&backend);
            let tx_bg = fetch_tx.clone();
            std::thread::spawn(move || {
                match SharedBackend::lock_send(
                    &backend_bg,
                    BackendCommand::DisconnectBroker { broker_id },
                ) {
                    Ok(BackendResponse::SystemSnapshot { data }) => {
                        // Hand the snapshot to the UI pump: it owns
                        // `current_workspace` (Rc) and applies the projection.
                        let _ = tx_bg.send(FetchResult::System(Some(data)));
                    }
                    Ok(BackendResponse::Error { data }) => {
                        eprintln!("Broker disconnect failed: {}", data.message);
                        let msg = data.message.clone();
                        let _ = slint::invoke_from_event_loop(move || {
                            if let Some(ui) = handle_bg.upgrade() {
                                ui.set_conn_is_failed(true);
                                ui.set_conn_error_message(msg.into());
                                ui.set_conn_pill_label("Connection Failed".into());
                                ui.set_conn_pill_tone(3);
                                ui.set_conn_cta_enabled(true);
                                ui.set_conn_form_enabled(true);
                            }
                        });
                    }
                    Ok(_) => {
                        eprintln!("Broker disconnect: unexpected response");
                        let _ = slint::invoke_from_event_loop(move || {
                            if let Some(ui) = handle_bg.upgrade() {
                                ui.set_conn_is_failed(true);
                                ui.set_conn_error_message(
                                    "Disconnect failed — unexpected backend response.".into(),
                                );
                                ui.set_conn_pill_label("Connection Failed".into());
                                ui.set_conn_pill_tone(3);
                                ui.set_conn_cta_enabled(true);
                                ui.set_conn_form_enabled(true);
                            }
                        });
                    }
                    Err(err) => {
                        eprintln!("Broker disconnect failed: {err}");
                        let err_str = err.to_string();
                        let _ = slint::invoke_from_event_loop(move || {
                            if let Some(ui) = handle_bg.upgrade() {
                                ui.set_conn_is_failed(true);
                                ui.set_conn_error_message(
                                    format!("Disconnect failed: {err_str}").into(),
                                );
                                ui.set_conn_pill_label("Connection Failed".into());
                                ui.set_conn_pill_tone(3);
                                ui.set_conn_cta_enabled(true);
                                ui.set_conn_form_enabled(true);
                            }
                        });
                    }
                }
            });
        });
    }
    {
        let handle = ui.as_weak();
        ui.on_broker_add_requested(move || {
            println!("Add broker requested");
            if let Some(ui) = handle.upgrade() {
                ui.set_conn_status_message(
                    "Supported venues (Zerodha, FYERS) are registered by backend config — select one on the left to configure."
                        .into(),
                );
            }
        });
    }
    // REMOVE wiring removed with the footer (no backend remove verb exists).
    {
        // CONFIG SAVE (save-only, never connects): one field is stored via
        // `configure` in the owner of the session (EC2 gateway in remote
        // mode, local vault otherwise). Connecting is an explicit CONNECT
        // press — a save must never trigger authentication.
        let handle = ui.as_weak();
        let backend = Arc::clone(&backend);
        let cur_ws = current_workspace.clone();
        let fetch_tx = fetch_tx.clone();
        let remote_cmd = remote_command_tx.clone();
        let form_state = broker_form.clone();
        let gate = live_state.clone();
        ui.on_broker_config_saved(
            move |key: slint::SharedString, value: slint::SharedString| {
                let key = key.as_str().trim().to_string();
                let value = value.as_str().trim().to_string();
                let clean_val = value.replace('\u{2022}', "").trim().to_string();
                if clean_val.is_empty() {
                    return;
                }
                // Remote mode: production credentials live on EC2 only.
                if let Some(ref sender) = remote_cmd {
                    let broker_id = form_state.borrow().broker_id.clone();
                    let keys = form_state.borrow().keys.clone();
                    let mut creds = serde_json::Map::new();
                    if keys.is_empty() || !keys.contains(&key) {
                        if let Some(ui) = handle.upgrade() {
                            ui.set_conn_error_message(
                                "Credential schema not loaded — cannot save this field.".into(),
                            );
                        }
                        return;
                    }
                    creds.insert(key.clone(), serde_json::Value::String(clean_val));
                    send_remote_broker_command(
                        &handle,
                        sender,
                        &gate,
                        "save_broker_credentials",
                        &broker_id,
                        Some(serde_json::Value::Object(creds)),
                        "Saving broker configuration…",
                    );
                    return;
                }
                let broker_id = cur_ws.borrow().operation_broker_id();
                if broker_id.trim().is_empty() {
                    if let Some(ui) = handle.upgrade() {
                        ui.set_conn_error_message("No broker loaded yet — cannot save.".into());
                    }
                    return;
                }
                println!("Broker config saved for '{}' (key '{}')", broker_id, key);
                let mut credentials = std::collections::HashMap::new();
                credentials.insert(key, clean_val);
                let handle_bg = handle.clone();
                let backend_bg = Arc::clone(&backend);
                let tx_bg = fetch_tx.clone();
                std::thread::spawn(move || {
                    match SharedBackend::lock_send(
                        &backend_bg,
                        BackendCommand::SaveBrokerCredentials {
                            broker_id,
                            credentials,
                        },
                    ) {
                        Ok(BackendResponse::SystemSnapshot { data }) => {
                            // Hand the snapshot to the UI pump: it owns
                            // `current_workspace` (Rc) and applies the projection.
                            let _ = tx_bg.send(FetchResult::System(Some(data)));
                        }
                        Ok(BackendResponse::Error { data }) => {
                            eprintln!("Broker config save failed: {}", data.message);
                            let msg = data.message.clone();
                            let _ = slint::invoke_from_event_loop(move || {
                                if let Some(ui) = handle_bg.upgrade() {
                                    ui.set_conn_is_failed(true);
                                    ui.set_conn_error_message(msg.into());
                                    ui.set_conn_pill_label("Connection Failed".into());
                                    ui.set_conn_pill_tone(3);
                                    ui.set_conn_cta_enabled(true);
                                    ui.set_conn_form_enabled(true);
                                }
                            });
                        }
                        Ok(_) => {
                            eprintln!("Broker config save: unexpected response");
                            let _ = slint::invoke_from_event_loop(move || {
                                if let Some(ui) = handle_bg.upgrade() {
                                    ui.set_conn_is_failed(true);
                                    ui.set_conn_error_message(
                                        "Config save failed — unexpected backend response.".into(),
                                    );
                                    ui.set_conn_pill_label("Connection Failed".into());
                                    ui.set_conn_pill_tone(3);
                                    ui.set_conn_cta_enabled(true);
                                    ui.set_conn_form_enabled(true);
                                }
                            });
                        }
                        Err(err) => {
                            eprintln!("Broker config save IPC error: {err}");
                            let err_str = err.to_string();
                            let _ = slint::invoke_from_event_loop(move || {
                                if let Some(ui) = handle_bg.upgrade() {
                                    ui.set_conn_is_failed(true);
                                    ui.set_conn_error_message(
                                        format!("Config save failed: {err_str}").into(),
                                    );
                                    ui.set_conn_pill_label("Connection Failed".into());
                                    ui.set_conn_pill_tone(3);
                                    ui.set_conn_cta_enabled(true);
                                    ui.set_conn_form_enabled(true);
                                }
                            });
                        }
                    }
                });
            },
        );
    }
    {
        // PASTE is a pure UI fill — never persists, never connects. The pasted
        // value lands in the field and waits for an explicit SAVE or CONNECT.
        let handle = ui.as_weak();
        ui.on_broker_paste_requested(move |idx: i32| {
            // clipboard-win is a Windows-only crate (empty elsewhere), so the
            // read itself is platform-gated; other platforms report unavailable.
            #[cfg(windows)]
            let pasted = clipboard_win::get_clipboard_string().ok();
            #[cfg(not(windows))]
            let pasted: Option<String> = None;
            if let Some(text) = pasted {
                let trimmed = text.trim();
                let clean_text = trimmed.replace('\u{2022}', "").trim().to_string();
                if clean_text.is_empty() {
                    return;
                }
                println!(
                    "Broker paste requested for field {idx}: length {}",
                    clean_text.len()
                );
                if let Some(ui) = handle.upgrade() {
                    let s = slint::SharedString::from(clean_text.as_str());
                    match idx {
                        0 => ui.set_broker_field_v0(s),
                        1 => ui.set_broker_field_v1(s),
                        2 => ui.set_broker_field_v2(s),
                        3 => ui.set_broker_field_v3(s),
                        4 => ui.set_broker_field_v4(s),
                        5 => ui.set_broker_field_v5(s),
                        _ => {
                            eprintln!("Broker paste ignored: no field {idx}");
                            ui.set_conn_error_message(
                                format!("Paste ignored: no field {idx}").into(),
                            );
                        }
                    }
                }
            } else {
                eprintln!("Broker paste failed: clipboard empty or unavailable");
            }
        });
    }
    // Launch initial backend & workspace hydration asynchronously so `ui.run()`
    // presents the native window immediately without waiting for Python spawn or
    // snapshots; Retry re-invokes this same pipeline with a new generation.
    let launch_startup_sequence: Rc<dyn Fn(u64)> = Rc::new({
        let backend = Arc::clone(&backend);
        let tx = fetch_tx.clone();
        let startup_gen = Arc::clone(&startup_gen);
        let window_closed = Arc::clone(&window_closed);
        let data_dir = data_dir.clone();
        let strategy_dir = strategy_dir.clone();
        let snapshot_symbol = snapshot_symbol.clone();
        let snapshot_timeframe = snapshot_timeframe.clone();
        let restore_payload = restore_payload.clone();
        let limit_tracker = snapshot_limit_tracker.clone();
        let skip_lab = visual_kind.is_some();
        move |gen: u64| {
            let backend = Arc::clone(&backend);
            let tx = tx.clone();
            let startup_gen = Arc::clone(&startup_gen);
            let window_closed = Arc::clone(&window_closed);
            let data_dir = data_dir.clone();
            let strategy_dir = strategy_dir.clone();
            let snapshot_symbol = snapshot_symbol.clone();
            let snapshot_timeframe = snapshot_timeframe.clone();
            let restore_payload = restore_payload.clone();
            let limit_tracker = limit_tracker.clone();
            std::thread::spawn(move || {
                let stale = || {
                    window_closed.load(Ordering::SeqCst)
                        || startup_gen.load(Ordering::SeqCst) != gen
                };
                let _ = tx.send(FetchResult::StartupBanner(
                    gen,
                    Ok(Some("Starting VAYREN engine & symbol discovery…".into())),
                ));
                let (spawned, ready_data) = match PythonBackend::spawn(&data_dir, &strategy_dir) {
                    Ok(pair) => pair,
                    Err(err) => {
                        let _ = tx.send(FetchResult::StartupBanner(
                            gen,
                            Err(format!("Backend failed to start: {err}")),
                        ));
                        return;
                    }
                };
                if stale() {
                    let _ = spawned.shutdown();
                    return;
                }
                println!(
                    "Backend ready: {} v{}",
                    ready_data.backend, ready_data.version
                );
                backend.set(spawned);

                if stale() {
                    return;
                }
                match SharedBackend::lock_send(&backend, BackendCommand::ListSymbols) {
                    Ok(BackendResponse::SymbolsListed { data }) => {
                        println!("Backend returned {} symbols", data.symbols.len());
                    }
                    Ok(BackendResponse::Error { data }) => {
                        let _ = tx.send(FetchResult::StartupBanner(
                            gen,
                            Err(format!("Symbol discovery failed: {}", data.message)),
                        ));
                        return;
                    }
                    Ok(other) => {
                        let _ = tx.send(FetchResult::StartupBanner(
                            gen,
                            Err(format!("Symbol discovery unexpected response ({other:?})")),
                        ));
                        return;
                    }
                    Err(err) => {
                        let _ = tx.send(FetchResult::StartupBanner(
                            gen,
                            Err(format!("Symbol discovery failed: {err}")),
                        ));
                        return;
                    }
                }

                if stale() {
                    return;
                }
                let _ = tx.send(FetchResult::StartupBanner(
                    gen,
                    Ok(Some("Loading market chart & workspaces…".into())),
                ));
                limit_tracker.record(interactive_limit);
                match SharedBackend::lock_send(
                    &backend,
                    BackendCommand::GetMarketSnapshot {
                        symbol: snapshot_symbol,
                        timeframe: snapshot_timeframe,
                        limit: interactive_limit,
                        restore: restore_payload,
                        include_symbols: Some(true),
                        include_strategy: Some(false),
                        fast_switch: Some(true),
                    },
                ) {
                    Ok(BackendResponse::MarketSnapshot { data }) => {
                        let _ = tx.send(FetchResult::StartupMarket(gen, data));
                    }
                    Ok(BackendResponse::Error { data }) => {
                        let _ = tx.send(FetchResult::StartupBanner(
                            gen,
                            Err(format!("Market snapshot failed: {}", data.message)),
                        ));
                        return;
                    }
                    Ok(other) => {
                        let _ = tx.send(FetchResult::StartupBanner(
                            gen,
                            Err(format!("Market snapshot unexpected response ({other:?})")),
                        ));
                        return;
                    }
                    Err(err) => {
                        let _ = tx.send(FetchResult::StartupBanner(
                            gen,
                            Err(format!("Market snapshot failed: {err}")),
                        ));
                        return;
                    }
                }

                if !skip_lab && !stale() {
                    match SharedBackend::lock_send(&backend, BackendCommand::GetLabSnapshot) {
                        Ok(BackendResponse::LabSnapshot { data }) => {
                            let _ = tx.send(FetchResult::StartupLab(gen, data));
                        }
                        Ok(BackendResponse::Error { data }) => {
                            eprintln!("Lab snapshot failed: {}", data.message);
                        }
                        Ok(other) => eprintln!("Lab unexpected response ({other:?})"),
                        Err(err) => {
                            let _ = tx.send(FetchResult::StartupBanner(
                                gen,
                                Err(format!("Lab snapshot failed: {err}")),
                            ));
                            return;
                        }
                    }
                }
                if stale() {
                    return;
                }
                match SharedBackend::lock_send(&backend, BackendCommand::GetPortfolioSnapshot) {
                    Ok(BackendResponse::PortfolioSnapshot { data }) => {
                        let _ = tx.send(FetchResult::StartupPortfolio(gen, data));
                    }
                    Ok(BackendResponse::Error { data }) => {
                        eprintln!("Portfolio snapshot failed: {}", data.message);
                    }
                    Ok(other) => eprintln!("Portfolio unexpected response ({other:?})"),
                    Err(err) => {
                        let _ = tx.send(FetchResult::StartupBanner(
                            gen,
                            Err(format!("Portfolio snapshot failed: {err}")),
                        ));
                        return;
                    }
                }
                if stale() {
                    return;
                }
                match SharedBackend::lock_send(&backend, BackendCommand::GetResearchSnapshot) {
                    Ok(BackendResponse::ResearchSnapshot { data }) => {
                        let _ = tx.send(FetchResult::StartupResearch(gen, data));
                    }
                    Ok(BackendResponse::Error { data }) => {
                        eprintln!("Research snapshot failed: {}", data.message);
                    }
                    Ok(other) => eprintln!("Research unexpected response ({other:?})"),
                    Err(err) => {
                        let _ = tx.send(FetchResult::StartupBanner(
                            gen,
                            Err(format!("Research snapshot failed: {err}")),
                        ));
                        return;
                    }
                }
                if !is_remote && !stale() {
                    match SharedBackend::lock_send(&backend, BackendCommand::GetLiveSnapshot) {
                        Ok(BackendResponse::LiveSnapshot { data }) => {
                            let _ = tx.send(FetchResult::StartupLive(gen, data));
                        }
                        Ok(BackendResponse::Error { data }) => {
                            eprintln!("Live snapshot failed: {}", data.message);
                        }
                        Ok(other) => eprintln!("Live unexpected response ({other:?})"),
                        Err(err) => {
                            let _ = tx.send(FetchResult::StartupBanner(
                                gen,
                                Err(format!("Live snapshot failed: {err}")),
                            ));
                            return;
                        }
                    }
                }
                if stale() {
                    return;
                }
                match SharedBackend::lock_send(
                    &backend,
                    BackendCommand::GetSystemSnapshot { selected_id: None },
                ) {
                    Ok(BackendResponse::SystemSnapshot { data }) => {
                        let _ = tx.send(FetchResult::System(Some(data)));
                    }
                    Ok(BackendResponse::Error { data }) => {
                        eprintln!("System snapshot failed: {}", data.message);
                    }
                    Ok(other) => eprintln!("System unexpected response ({other:?})"),
                    Err(err) => {
                        let _ = tx.send(FetchResult::StartupBanner(
                            gen,
                            Err(format!("System snapshot failed: {err}")),
                        ));
                        return;
                    }
                }
                if !stale() {
                    let _ = tx.send(FetchResult::StartupBanner(gen, Ok(None)));
                }
            });
        }
    });
    {
        let backend_retry = Arc::clone(&backend);
        let gen_retry = Arc::clone(&startup_gen);
        let banner_retry = startup_banner_state.clone();
        let launch_retry = launch_startup_sequence.clone();
        let weak_retry = ui.as_weak();
        ui.on_startup_retry_requested(move || {
            let next_gen = gen_retry.fetch_add(1, Ordering::SeqCst) + 1;
            backend_retry.clear();
            {
                let mut st = banner_retry.borrow_mut();
                *st = StartupBannerState::loading(next_gen, "Retrying VAYREN backend startup…");
                if let Some(ui) = weak_retry.upgrade() {
                    startup::apply_startup_banner(&ui, &st);
                }
            }
            launch_retry(next_gen);
        });
    }
    launch_startup_sequence(startup_gen.load(Ordering::SeqCst));

    shell::apply_zoom(&ui, &zoom.borrow());
    shell::apply_lab(&ui, &lab_state.borrow());
    shell::apply_portfolio(&ui, &portfolio_state.borrow());
    shell::apply_research(&ui, &research_state.borrow());
    shell::apply_live(&ui, &live_state.borrow());
    // Cross-runtime entry point: `--screen <name>` preselects that screen;
    // default stays Lab in local mode, Live in remote mode.
    let has_screen_arg = argv.iter().any(|a| a.starts_with("--screen"));
    let initial = if is_remote && !has_screen_arg {
        shell::initial_screen(&["--screen".to_string(), "live".to_string()])
    } else if !has_screen_arg {
        saved_ui
            .market_chart
            .as_ref()
            .and_then(|chart| chart.last_screen.as_deref())
            .and_then(shell::screen_from_name)
            .unwrap_or_else(|| shell::initial_screen(&argv))
    } else {
        shell::initial_screen(&argv)
    };
    shell::select(&ui, initial);
    {
        let weak_close = ui.as_weak();
        let market_close = market_state.clone();
        let backend_close = Arc::clone(&backend);
        let settings_close = settings_writer.clone();
        let closed_flag = Arc::clone(&window_closed);
        ui.window().on_close_requested(move || {
            // Persist the normal restore rectangle before the window goes
            // away; the OS query returns the un-maximized bounds even when
            // the user closes a maximized window.
            if let Some(ui) = weak_close.upgrade() {
                if let Some(saved_window) =
                    vayren_shell::window_geometry::capture_window_state(&ui.window())
                {
                    let mut settings = settings_close.settings();
                    settings.window = Some(saved_window);
                    settings_close.store_now(settings);
                }
            }
            // Trailing layout writes must land even if the window closes inside
            // the debounce window.
            settings_close.flush();
            // Never trap the OS Close button (`x`). If a download worker is active,
            // fire an immediate non-blocking cancel signal so SQLite commits and
            // lock files unwind safely while `backend.shutdown()` joins cleanly.
            if market_close.borrow().download.is_active() {
                let b = Arc::clone(&backend_close);
                std::thread::spawn(move || {
                    let _ = SharedBackend::lock_send(&b, BackendCommand::CancelDownload);
                });
            }
            closed_flag.store(true, Ordering::SeqCst);
            slint::CloseRequestResponse::HideWindow
        });
    }
    println!("VAYREN UI ready - entering event loop");
    startup::log_startup("entering ui.run()");
    ui.run()?;
    window_closed.store(true, Ordering::SeqCst);
    startup::log_startup("ui.run() exited cleanly");
    // Fallback capture for shutdown paths that bypass the close callback.
    if let Some(saved_window) = vayren_shell::window_geometry::capture_window_state(&ui.window()) {
        let mut settings = settings_writer.settings();
        settings.window = Some(saved_window);
        settings_writer.store_now(settings);
    }
    settings_writer.flush();

    // Shutdown backend
    println!("Shutting down Python backend...");
    backend.shutdown_if_present()?;
    println!("VAYREN shutdown complete");

    Ok(())
}

/// Paint the gateway's immediate `command_accepted` frame for an async
/// lifecycle command. START/STOP is visibly in flight from the click, before
/// the backend build finishes — never a dead button.
fn apply_lifecycle_accepted(state: &mut live::LiveState, action: &str) {
    match action {
        "start" => {
            state.session = live::SessionStatus::Starting;
            state.pending_action = Some("start".into());
            state.pending_since = Some(Instant::now());
            state.action_note = Some("START accepted — initializing live engine".into());
            state.lifecycle_stage = "accepted".into();
            state.lifecycle_detail = "accepted by gateway".into();
            state.lifecycle_done = 0;
            state.lifecycle_total = 0;
        }
        "stop" => {
            state.session = live::SessionStatus::Stopping;
            state.pending_action = Some("stop".into());
            state.pending_since = Some(Instant::now());
            state.action_note = Some("STOP accepted — disarming before teardown".into());
            state.lifecycle_stage = "disarming".into();
            state.lifecycle_detail = "STOP accepted — disarming before teardown".into();
            state.lifecycle_done = 0;
            state.lifecycle_total = 0;
        }
        _ => {}
    }
}

/// Paint one `command_progress` frame for the lifecycle currently pending.
/// Strictly correlated: a stale frame from an older command never moves the
/// current one, so a preempted START cannot overwrite the STOP's progress.
fn apply_lifecycle_progress(
    state: &mut live::LiveState,
    action: &str,
    payload: &serde_json::Value,
) {
    if state.pending_action.as_deref() != Some(action) {
        return;
    }
    let stage = payload
        .get("stage")
        .and_then(|s| s.as_str())
        .unwrap_or("")
        .trim();
    if stage.is_empty() {
        return;
    }
    state.lifecycle_stage = stage.to_string();
    state.lifecycle_detail = payload
        .get("detail")
        .and_then(|d| d.as_str())
        .unwrap_or("")
        .to_string();
    state.lifecycle_done = payload.get("done").and_then(|d| d.as_i64()).unwrap_or(0);
    state.lifecycle_total = payload.get("total").and_then(|d| d.as_i64()).unwrap_or(0);
    // The gateway is actively answering (broker auth / socket setup / session
    // build). Keep the pending-action timeout at bay so a slow START is never
    // mislabelled "backend did not answer" while progress is still arriving.
    state.touch_pending();
    match action {
        "start" => state.session = live::SessionStatus::Starting,
        "stop" => state.session = live::SessionStatus::Stopping,
        _ => {}
    }
}

/// Apply a `command_result` ack for a control command. The pending intent is
/// cleared ONLY when the ack names it: an unrelated ack (broker form, server
/// op, select_broker) must never unstick a START/STOP that is still running.
fn apply_lifecycle_ack(
    state: &mut live::LiveState,
    action: &str,
    ok: bool,
    detail: &str,
    payload: &serde_json::Value,
) {
    if state.pending_action.as_deref() == Some(action) {
        state.pending_action = None;
        state.pending_since = None;
    }
    if action == "start" {
        state.action_note = Some(if ok {
            "start confirmed by backend".to_string()
        } else {
            format!("start refused — {detail}")
        });
        if ok {
            let s_status = payload
                .get("session_status")
                .and_then(|s| s.as_str())
                .unwrap_or("");
            if s_status == "STARTING" {
                state.session = live::SessionStatus::Starting;
                state.pending_action = Some("start".into());
                state.pending_since = Some(Instant::now());
                state.action_note = Some("start in progress — initializing live engine".into());
            } else {
                state.session = live::SessionStatus::Running;
                if state.start_epoch_secs.is_none() {
                    state.start_epoch_secs = Some(
                        std::time::SystemTime::now()
                            .duration_since(std::time::UNIX_EPOCH)
                            .map(|d| d.as_secs_f64())
                            .unwrap_or(0.0),
                    );
                }
                state.action_note = None;
                state.lifecycle_stage = "done".into();
                state.lifecycle_detail = "session running".into();
                state.lifecycle_done = 0;
                state.lifecycle_total = 0;
            }
        } else {
            state.session = live::SessionStatus::Stopped;
            state.lifecycle_stage = "cancelled".into();
            state.lifecycle_detail = detail.to_string();
        }
    } else if action == "stop" {
        state.action_note = Some(if ok {
            "stop confirmed by backend".to_string()
        } else {
            format!("stop refused — {detail}")
        });
        if ok {
            state.session = live::SessionStatus::Stopped;
            state.start_epoch_secs = None;
            state.lifecycle_stage = "done".into();
            state.lifecycle_detail = "session stopped".into();
            state.lifecycle_done = 0;
            state.lifecycle_total = 0;
        } else {
            state.lifecycle_stage = "refused".into();
            state.lifecycle_detail = detail.to_string();
        }
    }
    if let Some(snapshot) = payload.get("snapshot") {
        if snapshot.is_object() {
            vayren_shell::remote_live::apply_remote_sections(state, snapshot, false);
        }
    }
}

fn apply_remote_snapshot_header_ui(
    ui: &vayren_shell::AppWindow,
    state: &mut vayren_shell::live::LiveState,
    sections: &serde_json::Value,
    stale: bool,
) {
    if let Some(worker) = sections.get("worker").and_then(|w| w.as_object()) {
        let status = worker
            .get("status")
            .and_then(|s| s.as_str())
            .unwrap_or("STOPPED");
        let running = worker
            .get("running")
            .and_then(|r| r.as_bool())
            .unwrap_or(false);
        if stale {
            let stale_worker = if running {
                "RUNNING (STALE)".to_string()
            } else {
                format!("{status} (STALE)")
            };
            ui.set_worker_status(slint::SharedString::from(stale_worker));
            ui.set_worker_status_tone(2);
            ui.set_server_status(slint::SharedString::from("STALE"));
            ui.set_server_status_tone(2);
        } else {
            ui.set_worker_status(slint::SharedString::from(status));
            ui.set_worker_status_tone(if running {
                1
            } else if status == "ERROR" {
                3
            } else {
                0
            });
            ui.set_server_status(slint::SharedString::from("CONNECTED"));
            ui.set_server_status_tone(1);
        }
    } else if stale {
        ui.set_server_status(slint::SharedString::from("STALE"));
        ui.set_server_status_tone(2);
    }
    if let Some(sc) = sections.get("server_code").and_then(|s| s.as_object()) {
        let status = sc
            .get("status")
            .and_then(|v| v.as_str())
            .unwrap_or("SERVER CODE: UNKNOWN");
        ui.set_server_code_status(slint::SharedString::from(status));
        state.server_code_status = status.to_string();
    }
}

fn extract_host_label(url: &str) -> String {
    let stripped = url
        .trim()
        .strip_prefix("wss://")
        .or_else(|| url.trim().strip_prefix("ws://"))
        .unwrap_or(url.trim());
    let host_port = stripped.split('/').next().unwrap_or("");
    let host = host_port.split(':').next().unwrap_or("");
    host.split('.').next().unwrap_or("").to_string()
}

fn mark_remote_broker_link_state(ui: &vayren_shell::AppWindow, label: &str) {
    use slint::Model;
    use vayren_domain::broker_connection::{progress_steps, ConnectionState};

    let (pill, tone, cta, desc, msg) = match label {
        "OFFLINE" | "ERROR" => (
            "Gateway Offline",
            3,
            "Gateway Offline",
            "EC2 gateway offline — broker session unverified until reconnect.",
            "EC2 gateway offline — broker session state unverified until reconnect.",
        ),
        "RECONNECTING" | "AUTHENTICATING" => (
            "Reconnecting…",
            2,
            "Reconnecting…",
            "Reconnecting to EC2 gateway — awaiting fresh broker session…",
            "Reconnecting to EC2 gateway — verifying broker session…",
        ),
        _ => return,
    };
    ui.set_conn_pill_label(pill.into());
    ui.set_conn_pill_tone(tone);
    ui.set_conn_is_connected(false);
    ui.set_conn_is_degraded(false);
    ui.set_conn_cta_enabled(false);
    ui.set_conn_cta_label(cta.into());
    ui.set_conn_cta_arrow(false);
    ui.set_conn_disconnect_enabled(false);
    ui.set_conn_disconnect_visible(false);
    ui.set_conn_description(desc.into());
    ui.set_conn_status_message(msg.into());
    ui.set_conn_progress(
        Rc::new(slint::VecModel::from(
            progress_steps(ConnectionState::Ready)
                .into_iter()
                .map(|s| vayren_shell::ProgressStepView {
                    index: s.index,
                    title: s.title.into(),
                    subtitle: s.subtitle.into(),
                    state: s.state,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    let rows: Vec<vayren_shell::BrokerRowView> = ui
        .get_conn_brokers()
        .iter()
        .map(|mut row| {
            if row.selected || row.connected {
                row.status_label = pill.into();
                row.status_tone = tone;
                row.connected = false;
            }
            row
        })
        .collect();
    if !rows.is_empty() {
        ui.set_conn_brokers(Rc::new(slint::VecModel::from(rows)).into());
    }
}

fn sync_remote_broker_to_local(
    sections: &mut serde_json::Value,
    prev_sections: Option<&serde_json::Value>,
    guard: &Rc<RefCell<vayren_shell::remote_live::BrokerSessionVersionGuard>>,
    last_key: &Rc<RefCell<String>>,
    dispatch: impl FnOnce(String, serde_json::Value),
) {
    let inst_id = sections
        .get("system")
        .and_then(|s| s.get("gateway_instance_id"))
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    if let Some(bs) = sections.get("broker_session").cloned() {
        if !guard.borrow_mut().should_accept(&inst_id, &bs) {
            if let Some(prev_bs) = prev_sections.and_then(|p| p.get("broker_session")).cloned() {
                if let Some(obj) = sections.as_object_mut() {
                    obj.insert("broker_session".to_string(), prev_bs);
                }
            }
            return;
        }
        let bid = bs.get("broker_id").and_then(|v| v.as_str()).unwrap_or("");
        let st = bs.get("state").and_then(|v| v.as_str()).unwrap_or("");
        let av = bs
            .get("auth_valid")
            .and_then(|v| v.as_bool())
            .unwrap_or(false);
        let ver = bs.get("version").and_then(|v| v.as_u64()).unwrap_or(0);
        let key = format!("{inst_id}|{bid}|{st}|{av}|{ver}");
        let mut slot = last_key.borrow_mut();
        if *slot != key {
            *slot = key;
            dispatch(inst_id, bs);
        }
    }
}

fn sync_restart_sm_ui(
    ui: &vayren_shell::AppWindow,
    sm: &vayren_shell::restart_state::RestartStateMachine,
) {
    ui.set_server_restart_active(sm.is_busy());
    ui.set_server_op_busy(sm.is_busy());
    ui.set_server_op_tone(sm.tone);
    ui.set_server_op_feedback(slint::SharedString::from(sm.feedback.as_str()));
    ui.set_server_op_history(slint::SharedString::from(sm.history.as_str()));
}

fn observe_auth_watchdog(
    sections: &serde_json::Value,
    stale: bool,
    preferred_id: Option<&str>,
    auth_stuck: &Rc<RefCell<Option<(String, Instant, Option<Instant>)>>>,
    ui: &vayren_shell::AppWindow,
    cmd: &mpsc::Sender<vayren_shell::remote_live::RemoteCommand>,
) {
    if stale {
        return;
    }
    let Some(auth) = vayren_shell::remote_live::authoritative_broker_for(sections, preferred_id)
    else {
        *auth_stuck.borrow_mut() = None;
        return;
    };
    let verdict = vayren_shell::remote_live::session_verdict(&auth);
    if !verdict.in_progress {
        *auth_stuck.borrow_mut() = None;
        return;
    }
    let now = Instant::now();
    let mut slot = auth_stuck.borrow_mut();
    let should_probe = match slot.as_mut() {
        Some((prev_id, started, last_probe)) if prev_id == &auth.broker_id => {
            let elapsed = now.saturating_duration_since(*started);
            if elapsed >= Duration::from_secs(60) {
                ui.set_conn_cta_enabled(true);
                ui.set_conn_form_enabled(true);
                ui.set_conn_status_message(
                    "Authentication check exceeded 60s — click Refresh or Retry to re-verify."
                        .into(),
                );
            } else if elapsed >= Duration::from_secs(40) {
                ui.set_conn_status_message(
                    "Waiting on broker authentication (>40s) — verifying current state…".into(),
                );
            }
            if elapsed >= Duration::from_secs(40)
                && last_probe.map_or(true, |p| {
                    now.saturating_duration_since(p) >= Duration::from_secs(10)
                })
            {
                *last_probe = Some(now);
                true
            } else {
                false
            }
        }
        _ => {
            *slot = Some((auth.broker_id.clone(), now, None));
            false
        }
    };
    if should_probe {
        let _ = cmd.send(vayren_shell::remote_live::RemoteCommand {
            action: "broker_status".to_string(),
            params: serde_json::json!({ "broker_id": auth.broker_id }),
        });
    }
}

fn apply_health_payload_ui(
    ui: &vayren_shell::AppWindow,
    payload: &serde_json::Value,
    set_feedback: bool,
) {
    let ec2_status = payload
        .get("ec2_status")
        .and_then(|v| v.as_str())
        .unwrap_or("HEALTHY");
    let gw_status = payload
        .get("gateway_status")
        .and_then(|v| v.as_str())
        .unwrap_or("ACTIVE");
    let gw_pid = payload
        .get("gateway_pid")
        .and_then(|v| v.as_u64())
        .unwrap_or(0);
    let worker_status = payload
        .get("trading_worker_status")
        .and_then(|v| v.as_str())
        .unwrap_or("STOPPED");
    let uptime = payload
        .get("uptime")
        .and_then(|v| v.as_str())
        .unwrap_or("-");

    let mem_pct = payload
        .get("memory")
        .and_then(|m| m.get("percent"))
        .and_then(|p| p.as_f64())
        .unwrap_or(0.0);
    let disk_pct = payload
        .get("disk")
        .and_then(|d| d.get("percent"))
        .and_then(|p| p.as_f64())
        .unwrap_or(0.0);
    ui.set_server_metrics(slint::SharedString::from(format!(
        "RAM: {:.0}% · Disk: {:.0}% · Up: {}",
        mem_pct, disk_pct, uptime
    )));

    ui.set_server_status(slint::SharedString::from(if ec2_status == "HEALTHY" {
        "CONNECTED"
    } else {
        ec2_status
    }));
    ui.set_server_status_tone(if ec2_status == "HEALTHY" { 1 } else { 3 });
    ui.set_worker_status(slint::SharedString::from(worker_status));
    ui.set_worker_status_tone(if worker_status == "RUNNING" {
        1
    } else if worker_status == "ERROR" {
        3
    } else {
        0
    });
    // Exact worker failure reason (Dec-16 fix): current status_reason wins,
    // persisted last_error_reason explains a restored STOPPED/"old ERROR".
    // 429 governor cooldown is shown as a live countdown value, never hidden.
    let worker_reason_cur = payload
        .get("trading_worker_status_reason")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim();
    let worker_reason_last = payload
        .get("trading_worker_last_error_reason")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim();
    let worker_reason_last_at = payload
        .get("trading_worker_last_error_at")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim();
    let cooldown_s = payload
        .get("api_usage")
        .and_then(|u| u.get("cooldown_remaining_s"))
        .and_then(|v| v.as_f64())
        .unwrap_or(0.0);
    let mut worker_reason = String::new();
    if worker_status == "ERROR" {
        let base = if !worker_reason_cur.is_empty() {
            worker_reason_cur
        } else {
            worker_reason_last
        };
        if !base.is_empty() {
            worker_reason = format!("✕ {}", base);
        }
    } else if !worker_reason_last.is_empty() && worker_status == "STOPPED" {
        let day = if worker_reason_last_at.len() >= 10 {
            &worker_reason_last_at[..10]
        } else {
            worker_reason_last_at
        };
        worker_reason = if day.is_empty() {
            format!("Last failure: {}", worker_reason_last)
        } else {
            format!("Last failure {}: {}", day, worker_reason_last)
        };
    }
    if cooldown_s > 0.5 {
        let cd = format!(" · API 429 cooldown {}s", cooldown_s.ceil() as u64);
        worker_reason.push_str(&cd);
    }
    if worker_reason.chars().count() > 160 {
        worker_reason = worker_reason.chars().take(159).collect();
        worker_reason.push('…');
    }
    ui.set_worker_reason(slint::SharedString::from(worker_reason));

    if let Some(sc) = payload.get("server_code").and_then(|v| v.as_object()) {
        let sc_status = sc
            .get("status")
            .and_then(|v| v.as_str())
            .unwrap_or("SERVER CODE: UNKNOWN");
        ui.set_server_code_status(slint::SharedString::from(sc_status));
        let mut footer = ui.get_live_footer();
        footer.server_code_status = slint::SharedString::from(sc_status);
        ui.set_live_footer(footer);
    }

    if set_feedback {
        let broker = payload
            .get("selected_broker")
            .and_then(|v| v.as_str())
            .unwrap_or("none");
        ui.set_server_op_tone(1);
        ui.set_server_op_feedback(slint::SharedString::from(format!(
            "✓ EC2 {} · Gateway {} (PID {}) · Worker {} · Broker {} · Up {}",
            ec2_status, gw_status, gw_pid, worker_status, broker, uptime
        )));
    }
}

fn apply_remote_link_header_ui(
    ui: &vayren_shell::AppWindow,
    state: &mut vayren_shell::live::LiveState,
    label: &str,
) {
    match label {
        "OFFLINE" | "ERROR" => {
            ui.set_server_status(slint::SharedString::from(label));
            ui.set_server_status_tone(3);
            ui.set_worker_status(slint::SharedString::from("UNKNOWN"));
            ui.set_worker_status_tone(0);
            ui.set_worker_reason(slint::SharedString::from(""));
            ui.set_server_code_status(slint::SharedString::from("SERVER CODE: UNKNOWN"));
            state.server_code_status = "SERVER CODE: UNKNOWN".to_string();
        }
        "STALE" => {
            ui.set_server_status(slint::SharedString::from("STALE"));
            ui.set_server_status_tone(2);
            if ui.get_worker_status().as_str() == "RUNNING" {
                ui.set_worker_status(slint::SharedString::from("RUNNING (STALE)"));
                ui.set_worker_status_tone(2);
            }
        }
        "CONNECTING" | "AUTHENTICATING" | "RECONNECTING" => {
            ui.set_server_status(slint::SharedString::from(label));
            ui.set_server_status_tone(2);
            if state.snapshot_time.trim().is_empty() {
                ui.set_worker_status(slint::SharedString::from("UNKNOWN"));
                ui.set_worker_status_tone(0);
                ui.set_worker_reason(slint::SharedString::from(""));
            } else if ui.get_worker_status().as_str() == "RUNNING" {
                ui.set_worker_status(slint::SharedString::from("RUNNING (STALE)"));
                ui.set_worker_status_tone(2);
            }
        }
        "CONNECTED" => {
            if state.snapshot_stale {
                ui.set_server_status(slint::SharedString::from("STALE"));
                ui.set_server_status_tone(2);
            } else {
                ui.set_server_status(slint::SharedString::from("CONNECTED"));
                ui.set_server_status_tone(1);
            }
        }
        _ => {}
    }
}

fn handle_remote_command_unknown_ui(
    ui: &vayren_shell::AppWindow,
    state: &mut vayren_shell::live::LiveState,
    server_op_pending: &Arc<Mutex<Option<Instant>>>,
    actions: &[String],
) {
    vayren_shell::remote_live::mark_unknown_commands(state, actions);
    if actions.iter().any(|a| a == "server_op") {
        if let Ok(mut lock) = server_op_pending.lock() {
            *lock = None;
        }
        ui.set_server_op_busy(false);
        ui.set_server_op_tone(2);
        ui.set_server_op_feedback(slint::SharedString::from(
            "⚠ Link dropped mid-command — outcome UNKNOWN; awaiting snapshot reconciliation",
        ));
    }
    if actions.iter().any(|a| action_is_broker_command(a)) {
        if let Ok(mut lock) = BROKER_PENDING.lock() {
            *lock = None;
        }
        ui.set_conn_pill_label("UNKNOWN".into());
        ui.set_conn_pill_tone(2);
        ui.set_conn_status_message(
            "⚠ Link dropped mid-broker request — outcome UNKNOWN; awaiting snapshot before retry"
                .into(),
        );
        ui.set_conn_cta_enabled(true);
        ui.set_conn_form_enabled(true);
    }
}

fn apply_server_op_ack(
    ui: &vayren_shell::AppWindow,
    ok: bool,
    detail: &str,
    payload: &serde_json::Value,
    pending_time: &Arc<Mutex<Option<Instant>>>,
) {
    if let Ok(mut lock) = pending_time.lock() {
        *lock = None;
    }
    ui.set_server_op_busy(false);

    if !ok {
        ui.set_server_op_tone(3);
        let err = if !detail.is_empty() {
            detail
        } else if let Some(e) = payload.get("error").and_then(|v| v.as_str()) {
            e
        } else {
            "Operation failed"
        };
        ui.set_server_op_feedback(slint::SharedString::from(format!("✕ {err}")));
        return;
    }

    let op = payload.get("op").and_then(|v| v.as_str()).unwrap_or("");
    match op {
        "health" => {
            apply_health_payload_ui(ui, payload, true);
        }
        "status" => {
            ui.set_server_op_tone(1);
            let port_ok = payload
                .get("port_8765_listening")
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
            ui.set_server_op_feedback(slint::SharedString::from(format!(
                "✓ Gateway Active · Loopback 8765: {}",
                if port_ok { "Listening" } else { "Down" }
            )));
        }
        "backup" => {
            ui.set_server_op_tone(1);
            let name = payload
                .get("archive_name")
                .and_then(|v| v.as_str())
                .unwrap_or("backup.tar.gz");
            let size = payload
                .get("size_bytes")
                .and_then(|v| v.as_u64())
                .unwrap_or(0);
            let sha = payload.get("sha256").and_then(|v| v.as_str()).unwrap_or("");
            let sha_short: String = sha.chars().take(8).collect();
            let size_kb = size / 1024;
            ui.set_server_op_feedback(slint::SharedString::from(format!(
                "✓ Backup Verified: {name} ({size_kb} KB, sha256:{sha_short})"
            )));
        }
        "check_code" => {
            let status = payload
                .get("status")
                .and_then(|v| v.as_str())
                .unwrap_or("SERVER CODE: UNKNOWN");
            ui.set_server_code_status(slint::SharedString::from(status));
            let mut footer = ui.get_live_footer();
            footer.server_code_status = slint::SharedString::from(status);
            ui.set_live_footer(footer);
        }
        "logs" => {
            ui.set_server_op_tone(1);
            let count = payload
                .get("lines_count")
                .and_then(|v| v.as_u64())
                .unwrap_or(0);
            let logs_arr = payload.get("logs").and_then(|v| v.as_array());
            let last_log = logs_arr
                .and_then(|a| a.last())
                .and_then(|v| v.as_str())
                .unwrap_or("");
            if count == 0 {
                ui.set_server_op_feedback(slint::SharedString::from(
                    "✓ Logs: 0 errors recorded today.",
                ));
            } else if !last_log.is_empty() {
                let snippet: String = last_log.chars().take(60).collect();
                ui.set_server_op_feedback(slint::SharedString::from(format!(
                    "✓ Logs: {count} errors. Latest: {snippet}…"
                )));
            } else {
                ui.set_server_op_feedback(slint::SharedString::from(format!(
                    "✓ Logs: {count} errors recorded today."
                )));
            }
        }
        "restart" => {
            ui.set_server_op_tone(2);
            ui.set_server_op_feedback(slint::SharedString::from(
                "↻ Gateway restart accepted — verifying gateway + worker health…",
            ));
        }
        _ => {
            ui.set_server_op_tone(1);
            ui.set_server_op_feedback(slint::SharedString::from(
                "✓ Operation completed successfully.",
            ));
        }
    }
}

fn wire_server_ops(
    ui: &vayren_shell::AppWindow,
    command_tx: Option<mpsc::Sender<vayren_shell::remote_live::RemoteCommand>>,
    pending_time: Arc<Mutex<Option<Instant>>>,
    restart_sm: Rc<RefCell<vayren_shell::restart_state::RestartStateMachine>>,
    silent_health_inflight: Rc<RefCell<bool>>,
) {
    let handle = ui.as_weak();
    let cmd = command_tx.clone();
    let pt = pending_time.clone();
    let rsm = restart_sm.clone();
    let silent_flag = silent_health_inflight.clone();
    ui.on_server_op_health(move || {
        println!("SERVER OP: health requested");
        if rsm.borrow().is_busy() {
            if let Some(ui) = handle.upgrade() {
                ui.set_server_op_feedback(slint::SharedString::from(
                    "Gateway restart verification in progress — please wait.",
                ));
            }
            return;
        }
        *silent_flag.borrow_mut() = false;
        if let Some(ui) = handle.upgrade() {
            ui.set_server_op_busy(true);
            ui.set_server_op_tone(0);
            ui.set_server_op_feedback(slint::SharedString::from("Checking server health..."));
        }
        if let Ok(mut lock) = pt.lock() {
            *lock = Some(Instant::now());
        }
        if let Some(ref sender) = cmd {
            let _ = sender.send(vayren_shell::remote_live::RemoteCommand {
                action: "server_op".to_string(),
                params: serde_json::json!({ "op": "health" }),
            });
        } else if let Some(ui) = handle.upgrade() {
            ui.set_server_op_busy(false);
            ui.set_server_op_tone(3);
            ui.set_server_op_feedback(slint::SharedString::from("✕ Remote gateway not connected"));
        }
    });

    let handle = ui.as_weak();
    let cmd = command_tx.clone();
    let pt = pending_time.clone();
    let rsm = restart_sm.clone();
    ui.on_server_op_backup(move || {
        println!("SERVER OP: backup requested");
        if rsm.borrow().is_busy() {
            return;
        }
        if let Some(ui) = handle.upgrade() {
            ui.set_server_op_busy(true);
            ui.set_server_op_tone(0);
            ui.set_server_op_feedback(slint::SharedString::from("Creating backup..."));
        }
        if let Ok(mut lock) = pt.lock() {
            *lock = Some(Instant::now());
        }
        if let Some(ref sender) = cmd {
            let _ = sender.send(vayren_shell::remote_live::RemoteCommand {
                action: "server_op".to_string(),
                params: serde_json::json!({ "op": "backup" }),
            });
        } else if let Some(ui) = handle.upgrade() {
            ui.set_server_op_busy(false);
            ui.set_server_op_tone(3);
            ui.set_server_op_feedback(slint::SharedString::from("✕ Remote gateway not connected"));
        }
    });

    let handle = ui.as_weak();
    let cmd = command_tx.clone();
    let _pt = pending_time.clone();
    ui.on_refresh_server_code(move || {
        println!("SERVER OP: refresh server code requested");
        if let Some(ui) = handle.upgrade() {
            ui.set_server_code_status(slint::SharedString::from("SERVER CODE: CHECKING"));
        }
        if let Some(ref sender) = cmd {
            let _ = sender.send(vayren_shell::remote_live::RemoteCommand {
                action: "server_op".to_string(),
                params: serde_json::json!({ "op": "check_code", "force": true }),
            });
        } else if let Some(ui) = handle.upgrade() {
            let output = std::process::Command::new("git")
                .args(["rev-parse", "HEAD"])
                .output();
            let local_sha = output
                .ok()
                .and_then(|o| String::from_utf8(o.stdout).ok())
                .unwrap_or_default()
                .trim()
                .to_string();
            let remote_output = std::process::Command::new("git")
                .args(["ls-remote", "origin", "refs/heads/main"])
                .output();
            let remote_sha = remote_output
                .ok()
                .and_then(|o| String::from_utf8(o.stdout).ok())
                .unwrap_or_default()
                .split_whitespace()
                .next()
                .unwrap_or("")
                .to_string();
            let status = if local_sha.is_empty() || remote_sha.is_empty() {
                "SERVER CODE: UNKNOWN"
            } else if local_sha.eq_ignore_ascii_case(&remote_sha) {
                "SERVER CODE: UPDATED"
            } else {
                "SERVER CODE: NOT UPDATED"
            };
            ui.set_server_code_status(slint::SharedString::from(status));
            let mut footer = ui.get_live_footer();
            footer.server_code_status = slint::SharedString::from(status);
            ui.set_live_footer(footer);
        }
    });

    let handle = ui.as_weak();
    let cmd = command_tx.clone();
    let pt = pending_time.clone();
    let rsm = restart_sm.clone();
    ui.on_server_op_logs(move || {
        println!("SERVER OP: logs requested");
        if rsm.borrow().is_busy() {
            return;
        }
        if let Some(ui) = handle.upgrade() {
            ui.set_server_op_busy(true);
            ui.set_server_op_tone(0);
            ui.set_server_op_feedback(slint::SharedString::from("Fetching error logs..."));
        }
        if let Ok(mut lock) = pt.lock() {
            *lock = Some(Instant::now());
        }
        if let Some(ref sender) = cmd {
            let _ = sender.send(vayren_shell::remote_live::RemoteCommand {
                action: "server_op".to_string(),
                params: serde_json::json!({ "op": "logs", "lines": 20 }),
            });
        } else if let Some(ui) = handle.upgrade() {
            ui.set_server_op_busy(false);
            ui.set_server_op_tone(3);
            ui.set_server_op_feedback(slint::SharedString::from("✕ Remote gateway not connected"));
        }
    });

    let handle = ui.as_weak();
    let cmd = command_tx;
    let pt = pending_time;
    let rsm = restart_sm;
    ui.on_server_op_restart(move || {
        println!("SERVER OP: restart requested");
        let Some(ref sender) = cmd else {
            if let Some(ui) = handle.upgrade() {
                ui.set_server_op_busy(false);
                ui.set_server_restart_active(false);
                ui.set_server_op_tone(3);
                ui.set_server_op_feedback(slint::SharedString::from(
                    "✕ Remote gateway not connected",
                ));
            }
            return;
        };
        let mut sm = rsm.borrow_mut();
        if let Err(dup_msg) = sm.begin_restart(Instant::now()) {
            if let Some(ui) = handle.upgrade() {
                ui.set_server_op_tone(2);
                ui.set_server_op_feedback(slint::SharedString::from(dup_msg));
            }
            return;
        }
        if let Some(ui) = handle.upgrade() {
            sync_restart_sm_ui(&ui, &sm);
        }
        if let Ok(mut lock) = pt.lock() {
            *lock = None;
        }
        let _ = sender.send(vayren_shell::remote_live::RemoteCommand {
            action: "server_op".to_string(),
            params: serde_json::json!({ "op": "restart", "confirmed": true }),
        });
    });
}

/// Refuse a remote CONNECT while the venue cooldown is armed.
///
/// The updated gateway also refuses its own armed cooldown, but the packaged
/// client may talk to an older server (and the click itself should never be
/// sent). Returns true when the click was consumed and the panel painted the
/// real countdown instead of another request.
fn remote_retry_guard(
    handle: &slint::Weak<vayren_shell::AppWindow>,
    form: &Rc<RefCell<vayren_shell::remote_live::RemoteBrokerForm>>,
) -> bool {
    let (remaining, venue) = {
        let state = form.borrow();
        (
            state.retry_remaining_s(),
            if state.broker_id.is_empty() {
                "Broker".to_string()
            } else {
                state.broker_id.to_uppercase()
            },
        )
    };
    if remaining == 0 {
        return false;
    }
    if let Some(ui) = handle.upgrade() {
        let note = format!("{venue} rate limited — retry in {remaining}s");
        ui.set_conn_is_failed(true);
        ui.set_conn_pill_label(format!("Rate Limited — {remaining}s").into());
        ui.set_conn_pill_tone(3);
        ui.set_conn_error_message(note.clone().into());
        ui.set_conn_status_message(note.into());
        ui.set_conn_cta_label(format!("Retry in {remaining}s").into());
        ui.set_conn_cta_enabled(false);
        ui.set_conn_form_enabled(true);
    }
    true
}

/// Send one broker-session command to the EC2 gateway with fail-closed
/// gating: an unknown venue, a read-only/down link, or a closed channel
/// paints an honest note and sends nothing. Credential values only leave
/// inside the authenticated command envelope — never into logs, notes, or
/// the panel. The optimistic paint claims activity only; the gateway's
/// resync snapshot repaints the real outcome.
fn send_remote_broker_command(
    handle: &slint::Weak<vayren_shell::AppWindow>,
    cmd: &mpsc::Sender<vayren_shell::remote_live::RemoteCommand>,
    gate: &Rc<RefCell<vayren_shell::live::LiveState>>,
    action: &str,
    broker_id: &str,
    credentials: Option<serde_json::Value>,
    progress_note: &str,
) {
    let Some(ui) = handle.upgrade() else {
        return;
    };
    // Immediate, local duplicate-command guard: the click is acknowledged by
    // the pill below, and a second click while a command is in flight is
    // consumed without ever reaching the gateway. The gateway also rejects a
    // repeated request_id; this is the first line of defence.
    if BROKER_PENDING.lock().map(|p| p.is_some()).unwrap_or(false) {
        ui.set_conn_status_message(
            "A broker command is already in progress — duplicate ignored.".into(),
        );
        return;
    }
    if broker_id.trim().is_empty() {
        ui.set_conn_status_message("No broker selected — pick a venue first.".into());
        return;
    }
    if !gate.borrow().bridge_wired {
        ui.set_conn_status_message(
            "Gateway link closed, stale, or read-only credential — request not sent.".into(),
        );
        return;
    }
    if action != "broker_status" && !gate.borrow().unreconciled_commands.is_empty() {
        ui.set_conn_status_message(
            "Previous command outcome UNKNOWN — awaiting post-reconnect snapshot before retry."
                .into(),
        );
        return;
    }
    let mut params = serde_json::Map::new();
    params.insert(
        "broker_id".to_string(),
        serde_json::Value::String(broker_id.to_string()),
    );
    if let Some(creds) = credentials {
        params.insert("credentials".to_string(), creds);
    }
    if cmd
        .send(vayren_shell::remote_live::RemoteCommand {
            action: action.to_string(),
            params: serde_json::Value::Object(params),
        })
        .is_err()
    {
        ui.set_conn_status_message("Gateway link closed — request not sent.".into());
        return;
    }
    // The click is acknowledged locally BEFORE any network work: no blocking
    // call is made on the UI thread, so this paint lands immediately.
    if let Ok(mut pending) = BROKER_PENDING.lock() {
        *pending = Some(Instant::now());
    }
    // Read/save actions must never paint a fake "Connecting…" pill: the
    // session state only changes on an explicit connect/disconnect.
    if action == "broker_status" || action == "save_broker_credentials" {
        ui.set_conn_status_message(progress_note.into());
    } else {
        let optimistic = if action == "safe_disconnect" {
            "STOPPING…"
        } else if action == "disconnect_broker" || action == "revoke_session" {
            "DISCONNECTING…"
        } else {
            "Connecting…"
        };
        ui.set_conn_pill_label(optimistic.into());
        ui.set_conn_pill_tone(2);
        ui.set_conn_is_failed(false);
        ui.set_conn_status_message(progress_note.into());

        // The optimistic paint is time-boxed and progress-aware: a slow venue
        // call keeps sending `command_progress`, which resets the shared
        // deadline. On a real silence we tell the operator what is unknown
        // and probe read-only — we never invent a DISCONNECTED verdict.
        let timeout_handle = handle.clone();
        let timeout_cmd = cmd.clone();
        let timeout_broker = broker_id.to_string();
        slint::Timer::single_shot(COMMAND_DEADLINE, move || {
            let Some(ui) = timeout_handle.upgrade() else {
                return;
            };
            let still_pending = BROKER_PENDING
                .lock()
                .map(|p| p.is_some_and(|t| t.elapsed() >= COMMAND_DEADLINE))
                .unwrap_or(true);
            if !still_pending || ui.get_conn_pill_label().as_str() != optimistic {
                return; // authoritative ack/progress already repainted
            }
            if let Ok(mut pending) = BROKER_PENDING.lock() {
                *pending = None;
            }
            ui.set_conn_pill_label("UNKNOWN".into());
            ui.set_conn_pill_tone(3);
            ui.set_conn_status_message(
                "✕ No gateway response — outcome UNKNOWN, run Gateway Health or Retry".into(),
            );
            let mut params = serde_json::Map::new();
            params.insert(
                "broker_id".to_string(),
                serde_json::Value::String(timeout_broker),
            );
            let _ = timeout_cmd.send(vayren_shell::remote_live::RemoteCommand {
                action: "broker_status".to_string(),
                params: serde_json::Value::Object(params),
            });
        });
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use slint::Model;

    fn test_ui() -> vayren_shell::AppWindow {
        i_slint_backend_testing::init_no_event_loop();
        vayren_shell::AppWindow::new().expect("window")
    }

    fn authority_for(state: &str) -> vayren_shell::remote_live::BrokerAuthority {
        let sections = serde_json::json!({
            "brokers": [{"id": "fyers", "display_name": "FYERS",
                "venue_subtitle": "FYERS API v3", "configured": true,
                "credential_schema": [
                    {"key": "app_id", "label": "App ID", "secret": false, "required": true},
                    {"key": "secret", "label": "Secret", "secret": true, "required": true}
                ],
                "session": {"broker_id": "fyers", "state": state, "auth_valid": false}}],
            "broker_session": {"broker_id": "fyers", "state": state, "auth_valid": false},
        });
        vayren_shell::remote_live::authoritative_broker(&sections).expect("authority")
    }

    /// The reported bug: a LOCAL "connected" paint leaves the CTA reading
    /// "Manage Connection" while the EC2 session says otherwise, and the
    /// button then does nothing. The authoritative paint must own the CTA.
    #[test]
    fn authoritative_paint_replaces_a_stale_local_cta_label() {
        let ui = test_ui();
        let form = Rc::new(RefCell::new(
            vayren_shell::remote_live::RemoteBrokerForm::default(),
        ));
        // A local workspace that verified this PC's own token.
        let mut local = BrokerWorkspace::empty();
        local.display_name = "FYERS".to_string();
        local.state = ConnectionState::Connected;
        local.can_connect = false;
        vayren_shell::shell::apply_connection(&ui, &local);
        assert_eq!(ui.get_conn_cta_label(), "Manage Connection");

        apply_authoritative_broker_ui(
            &ui,
            &serde_json::json!({}),
            &authority_for("LOGIN_REQUIRED"),
            &form,
        );

        assert_eq!(
            ui.get_conn_cta_label(),
            "Connect to Fyers",
            "the EC2 session owns the CTA, not the local paint"
        );
        assert!(
            ui.get_conn_cta_enabled(),
            "an expired session must stay retryable"
        );
        assert!(!ui.get_conn_is_connected());
        assert!(!ui.get_conn_disconnect_visible());
        assert_eq!(ui.get_conn_pill_label(), "Login Required");
    }

    /// EC2 DISCONNECTED: still an actionable, enabled control — never inert.
    #[test]
    fn disconnected_ec2_session_offers_an_enabled_connect_action() {
        let ui = test_ui();
        let form = Rc::new(RefCell::new(
            vayren_shell::remote_live::RemoteBrokerForm::default(),
        ));
        apply_authoritative_broker_ui(
            &ui,
            &serde_json::json!({}),
            &authority_for("DISCONNECTED"),
            &form,
        );
        assert_eq!(ui.get_conn_cta_label(), "Connect to Fyers");
        assert!(ui.get_conn_cta_enabled());
        assert!(ui.get_conn_form_enabled());
        assert_eq!(ui.get_conn_pill_label(), "Not Connected");
    }

    /// An in-flight authentication disables the CTA instead of pretending to
    /// offer a second one.
    #[test]
    fn in_progress_ec2_session_disables_the_cta() {
        let ui = test_ui();
        let form = Rc::new(RefCell::new(
            vayren_shell::remote_live::RemoteBrokerForm::default(),
        ));
        apply_authoritative_broker_ui(
            &ui,
            &serde_json::json!({}),
            &authority_for("VERIFYING"),
            &form,
        );
        assert!(!ui.get_conn_cta_enabled());
        assert!(!ui.get_conn_is_connected());
        assert!(!ui.get_conn_disconnect_visible());
    }

    /// A local snapshot may only paint the panel when no gateway owns it.
    #[test]
    fn a_local_snapshot_never_repaints_the_panel_with_a_gateway_link() {
        assert!(
            !local_system_paints_panel(true),
            "with a gateway link the local answer must not paint"
        );
        assert!(
            local_system_paints_panel(false),
            "without a gateway the local backend is the authority"
        );
    }

    /// The credential form must follow the EC2 schema, not the local one.
    #[test]
    fn authoritative_paint_builds_the_form_from_the_ec2_schema() {
        let ui = test_ui();
        let form = Rc::new(RefCell::new(
            vayren_shell::remote_live::RemoteBrokerForm::default(),
        ));
        apply_authoritative_broker_ui(
            &ui,
            &serde_json::json!({}),
            &authority_for("LOGIN_REQUIRED"),
            &form,
        );
        let keys: Vec<String> = ui
            .get_conn_fields()
            .iter()
            .map(|f| f.key.to_string())
            .collect();
        assert_eq!(keys, vec!["app_id".to_string(), "secret".to_string()]);
        let bound = form.borrow().clone();
        assert_eq!(bound.broker_id, "fyers");
        assert_eq!(
            bound.keys, keys,
            "the CONNECT click maps values onto these keys"
        );
    }

    /// When the authoritative broker is configured on EC2, credential inputs
    /// must be pre-filled with the saved sentinel so the user is never asked
    /// to re-type existing credentials locally.
    #[test]
    fn authoritative_paint_prefills_saved_sentinel_when_configured() {
        let ui = test_ui();
        let form = Rc::new(RefCell::new(
            vayren_shell::remote_live::RemoteBrokerForm::default(),
        ));
        apply_authoritative_broker_ui(
            &ui,
            &serde_json::json!({}),
            &authority_for("LOGIN_REQUIRED"),
            &form,
        );
        assert_eq!(
            ui.get_conn_saved_sentinel(),
            vayren_shell::shell::SAVED_CREDENTIAL_SENTINEL
        );
        assert_eq!(
            ui.get_broker_field_v0(),
            vayren_shell::shell::SAVED_CREDENTIAL_SENTINEL
        );
        assert_eq!(
            ui.get_broker_field_v1(),
            vayren_shell::shell::SAVED_CREDENTIAL_SENTINEL
        );
        assert_eq!(ui.get_conn_default_id(), "fyers");
    }

    /// Degraded market data leg (e.g. stale ticks on weekends) on an authenticated
    /// session must NEVER be painted as an authentication failure.
    #[test]
    fn degraded_market_data_does_not_paint_auth_failure() {
        let ui = test_ui();
        let form = Rc::new(RefCell::new(
            vayren_shell::remote_live::RemoteBrokerForm::default(),
        ));
        let sections = serde_json::json!({
            "broker_session": {
                "broker_id": "fyers",
                "state": "DEGRADED",
                "status_raw": "MARKET_DATA_NOT_READY",
                "configured": true,
                "desired": "CONNECTED",
                "auth_valid": true,
                "account_id": "XV29244",
                "reason": "account verified; degraded leg(s): market_data — FAILED: stale — no market data for 1096s"
            },
            "brokers": [{
                "id": "fyers",
                "display_name": "Fyers",
                "venue_subtitle": "FYERS API v3",
                "configured": true,
                "credential_schema": [
                    {"key": "app_id", "label": "App ID", "secret": false, "required": true},
                    {"key": "secret", "label": "Secret", "secret": true, "required": true}
                ],
                "checks": {
                    "account": "READY",
                    "connection": "READY",
                    "funds": "READY",
                    "market_data": "FAILED: stale — no market data for 1096s"
                }
            }],
            "broker": {
                "name": "Fyers",
                "status": "CONNECTED",
                "connected": true,
                "account_id": "XV29244",
                "reason": "account verified; degraded leg(s): market_data — FAILED: stale — no market data for 1096s"
            }
        });
        sync_broker_ui(&ui, &sections, &form);
        assert_eq!(ui.get_conn_pill_label(), "Connected (Degraded)");
        assert_eq!(ui.get_conn_pill_tone(), 2);
        assert!(ui.get_conn_is_connected());
        assert!(ui.get_conn_is_degraded());
        assert!(!ui.get_conn_is_failed());
        assert_eq!(
            ui.get_broker_field_v0(),
            vayren_shell::shell::SAVED_CREDENTIAL_SENTINEL
        );
    }

    #[test]
    fn a_garbage_limit_is_rejected_not_treated_as_no_limit() {
        // `--limit abc` used to parse to None, which the bridge reads as "no
        // limit" — silently upgrading a bounded startup fetch into an
        // UNBOUNDED one. An explicit flag that cannot be understood is an
        // error, not a default.
        assert_eq!(parse_limit(None).expect("absent flag"), None);
        assert_eq!(
            parse_limit(Some("150".to_string())).expect("int"),
            Some(150)
        );
        assert_eq!(
            parse_limit(Some(" 150 ".to_string())).expect("int"),
            Some(150)
        );
        assert_eq!(parse_limit(Some("0".to_string())).expect("zero"), Some(0));
        for bad in ["abc", "", "  ", "1.5", "-1", "150k", "١٥٠"] {
            assert!(
                parse_limit(Some(bad.to_string())).is_err(),
                "--limit {bad:?} must be rejected"
            );
        }
    }

    #[test]
    fn arg_value_reads_both_flag_spellings() {
        let argv: Vec<String> = ["--symbol", "RELIANCE", "--limit=150", "--flag"]
            .iter()
            .map(|s| s.to_string())
            .collect();
        assert_eq!(arg_value(&argv, "--symbol").as_deref(), Some("RELIANCE"));
        assert_eq!(arg_value(&argv, "--limit").as_deref(), Some("150"));
        assert_eq!(arg_value(&argv, "--missing"), None);
    }

    #[test]
    fn home_dir_is_never_empty_so_data_lands_in_a_stable_place() {
        // A blank home used to fall through to ".", putting the data folder in
        // whatever CWD the app was launched from.
        let home = home_dir();
        assert!(!home.trim().is_empty());
    }

    #[test]
    fn offline_link_sets_server_code_unknown_and_clears_broker_connected() {
        let ui = test_ui();
        let form = Rc::new(RefCell::new(
            vayren_shell::remote_live::RemoteBrokerForm::default(),
        ));
        apply_authoritative_broker_ui(
            &ui,
            &serde_json::json!({}),
            &authority_for("CONNECTED"),
            &form,
        );
        assert!(ui.get_conn_is_connected());

        let mut st = live::LiveState::default();
        ui.set_server_code_status("SERVER CODE: UPDATED".into());
        apply_remote_link_header_ui(&ui, &mut st, "OFFLINE");
        mark_remote_broker_link_state(&ui, "OFFLINE");

        assert_eq!(ui.get_server_code_status(), "SERVER CODE: UNKNOWN");
        assert_eq!(st.server_code_status, "SERVER CODE: UNKNOWN");
        assert!(!ui.get_conn_is_connected());
        assert_eq!(ui.get_conn_pill_label(), "Gateway Offline");
    }

    #[test]
    fn stale_snapshot_refuses_bright_green_broker_connected_and_preserves_typing() {
        let ui = test_ui();
        let form = Rc::new(RefCell::new(
            vayren_shell::remote_live::RemoteBrokerForm::default(),
        ));
        let auth = authority_for("CONNECTED");
        apply_authoritative_broker_ui(&ui, &serde_json::json!({}), &auth, &form);
        // Simulate operator actively typing a new secret on the same broker.
        ui.set_broker_field_v1("NEW-SECRET-INPUT".into());
        let sections = serde_json::json!({
            "broker_session": {"broker_id": "fyers", "state": "CONNECTED", "account_id": "XV1"},
            "brokers": [{"id": "fyers", "display_name": "FYERS", "configured": true,
                "credential_schema": [
                    {"key": "app_id", "label": "App ID", "secret": false, "required": true},
                    {"key": "secret", "label": "Secret", "secret": true, "required": true}
                ]}]
        });
        sync_broker_ui_selected(&ui, &sections, &form, Some("fyers"), true);
        assert_eq!(ui.get_broker_field_v1(), "NEW-SECRET-INPUT");
        assert_eq!(ui.get_conn_pill_label(), "Connected (Stale)");
        assert_eq!(ui.get_conn_pill_tone(), 2);
        assert!(ui.get_conn_is_degraded());
        assert_eq!(
            extract_host_label("wss://ip-172-31-12-198.taila678c5.ts.net/vayren/v1"),
            "ip-172-31-12-198"
        );
    }

    #[test]
    fn market_reply_context_rejects_stale_symbol_and_timeframe() {
        let meta = MarketFetchMeta {
            id: 7,
            generation: 3,
            symbol: Some("AAA".into()),
            timeframe: Some("15m".into()),
        };
        let current = serde_json::json!({"symbol": "AAA", "timeframe": "15m"});
        assert!(market_reply_context_matches(
            &Some(current),
            &meta,
            "AAA",
            "15m"
        ));
        // A late reply for the previous stock cannot revert the new header.
        let stale = serde_json::json!({"symbol": "BBB", "timeframe": "15m"});
        assert!(!market_reply_context_matches(
            &Some(stale),
            &meta,
            "AAA",
            "15m"
        ));
        let stale_tf = serde_json::json!({"symbol": "AAA", "timeframe": "1h"});
        assert!(!market_reply_context_matches(
            &Some(stale_tf),
            &meta,
            "AAA",
            "15m"
        ));
        // An untagged reply (no symbol/timeframe fields) for an earlier
        // request cannot land after the user switched to another symbol.
        let untagged = serde_json::json!({"plots_unchanged": false});
        assert!(!market_reply_context_matches(
            &Some(untagged),
            &meta,
            "CCC",
            "15m"
        ));
        assert!(!market_reply_context_matches(
            &Some(serde_json::json!({"plots_unchanged": false})),
            &meta,
            "AAA",
            "30m"
        ));
    }
}
