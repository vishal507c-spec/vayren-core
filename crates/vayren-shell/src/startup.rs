//! Window-first startup primitives, thread-safe backend slot, and single-instance guard.
//!
//! Keeps initial window creation free of synchronous Python IPC or timeout exits:
//! the window opens immediately, tracks startup progress / errors cleanly with
//! generation guards, supports user-triggered Retry inside the UI, and prevents
//! duplicate desktop shortcut clicks from launching colliding backends.

use crate::python_bridge::{
    BackendCommand, BackendResponse, BridgeError, BridgeResult, PythonBackend,
};
use crate::AppWindow;
use std::collections::hash_map::DefaultHasher;
use std::hash::{Hash, Hasher};
use std::path::Path;
use std::sync::{Arc, Mutex};

/// Mutex-guarded handle to an optionally initialized `PythonBackend`.
///
/// Allows `AppWindow` creation before `PythonBackend::spawn` completes and lets
/// the Retry flow replace a failed or watchdog-killed child cleanly.
#[derive(Clone, Default)]
pub struct SharedBackend {
    inner: Arc<Mutex<Option<Arc<PythonBackend>>>>,
}

impl SharedBackend {
    pub fn empty() -> Self {
        Self::default()
    }

    pub fn set(&self, backend: PythonBackend) -> Arc<PythonBackend> {
        let handle = Arc::new(backend);
        let prev = if let Ok(mut guard) = self.inner.lock() {
            guard.replace(Arc::clone(&handle))
        } else {
            None
        };
        if let Some(old) = prev {
            let _ = old.shutdown();
        }
        handle
    }

    pub fn clear(&self) {
        let prev = if let Ok(mut guard) = self.inner.lock() {
            guard.take()
        } else {
            None
        };
        if let Some(old) = prev {
            let _ = old.shutdown();
        }
    }

    fn current(&self) -> BridgeResult<Arc<PythonBackend>> {
        let guard = self
            .inner
            .lock()
            .map_err(|e| BridgeError(format!("backend slot lock: {e}")))?;
        guard
            .as_ref()
            .cloned()
            .ok_or_else(|| BridgeError("backend is still starting or failed — click Retry".into()))
    }

    pub fn send(&self, command: BackendCommand) -> BridgeResult<BackendResponse> {
        let handle = self.current()?;
        PythonBackend::lock_send(&handle, command)
    }

    /// Forward a live-delta push sink to the current backend, if spawned.
    pub fn set_push_sink(&self, tx: std::sync::mpsc::Sender<BridgeResult<String>>) -> bool {
        match self.current() {
            Ok(handle) => {
                handle.set_push_sink(tx);
                true
            }
            Err(_) => false,
        }
    }

    pub fn is_ready(&self) -> bool {
        self.inner
            .lock()
            .map(|guard| guard.is_some())
            .unwrap_or(false)
    }

    pub fn lock_send(backend: &Self, command: BackendCommand) -> BridgeResult<BackendResponse> {
        backend.send(command)
    }

    pub fn lock_send_cancel(backend: &Self) -> BridgeResult<()> {
        let handle = backend.current()?;
        PythonBackend::lock_send_cancel(&handle)
    }

    pub fn lock_send_streaming(
        backend: &Self,
        command: BackendCommand,
        on_progress: impl FnMut(serde_json::Value),
        on_error: impl FnMut(String),
    ) -> BridgeResult<BackendResponse> {
        backend.send_streaming(command, on_progress, on_error)
    }

    pub fn send_streaming(
        &self,
        command: BackendCommand,
        on_progress: impl FnMut(serde_json::Value),
        on_error: impl FnMut(String),
    ) -> BridgeResult<BackendResponse> {
        let handle = self.current()?;
        PythonBackend::lock_send_streaming(&handle, command, on_progress, on_error)
    }

    pub fn shutdown_if_present(&self) -> BridgeResult<()> {
        let handle = self
            .inner
            .lock()
            .map_err(|e| BridgeError(format!("backend slot lock: {e}")))?
            .take();
        if let Some(backend) = handle {
            backend.shutdown()?;
        }
        Ok(())
    }
}

/// UI startup banner state with monotonic generation guard so stale workers
/// from a previous attempt cannot overwrite a newer Retry attempt.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StartupBannerState {
    pub generation: u64,
    pub visible: bool,
    pub is_error: bool,
    pub message: String,
    pub retry_enabled: bool,
}

impl Default for StartupBannerState {
    fn default() -> Self {
        Self::loading(1, "Starting VAYREN backend…")
    }
}

impl StartupBannerState {
    pub fn loading(generation: u64, message: impl Into<String>) -> Self {
        Self {
            generation,
            visible: true,
            is_error: false,
            message: message.into(),
            retry_enabled: false,
        }
    }

    pub fn apply_step(&mut self, generation: u64, message: impl Into<String>) -> bool {
        if generation < self.generation {
            return false;
        }
        self.generation = generation;
        self.visible = true;
        self.is_error = false;
        self.message = message.into();
        self.retry_enabled = false;
        true
    }

    pub fn apply_error(&mut self, generation: u64, message: impl Into<String>) -> bool {
        if generation < self.generation {
            return false;
        }
        self.generation = generation;
        self.visible = true;
        self.is_error = true;
        self.message = message.into();
        self.retry_enabled = true;
        true
    }

    pub fn apply_ready(&mut self, generation: u64) -> bool {
        if generation < self.generation {
            return false;
        }
        self.generation = generation;
        self.visible = false;
        self.is_error = false;
        self.message.clear();
        self.retry_enabled = false;
        true
    }
}

pub fn apply_startup_banner(ui: &AppWindow, state: &StartupBannerState) {
    ui.set_startup_banner_visible(state.visible);
    ui.set_startup_banner_error(state.is_error);
    ui.set_startup_banner_message(state.message.as_str().into());
    ui.set_startup_retry_enabled(state.retry_enabled);
}

/// CLI probe and explicit multi-instance flags bypass single-instance locking.
pub fn should_enforce_single_instance(argv: &[String]) -> bool {
    !argv.iter().any(|arg| {
        matches!(
            arg.as_str(),
            "--probe" | "--probe-remote" | "--allow-multi-instance" | "--visual-check"
        ) || arg.starts_with("--visual-check=")
    })
}

/// Stable per-data-dir mutex name so duplicate shortcut launches collapse to the
/// existing window while isolated test data dirs remain independent.
pub fn single_instance_mutex_name(data_dir: &str) -> String {
    let canonical = std::fs::canonicalize(Path::new(data_dir))
        .map(|p| p.to_string_lossy().into_owned())
        .unwrap_or_else(|_| data_dir.trim().to_string());
    let normalized = canonical.trim_end_matches(['\\', '/']).to_ascii_lowercase();
    let mut hasher = DefaultHasher::new();
    normalized.hash(&mut hasher);
    format!("Local\\VAYREN_Desktop_{:016x}", hasher.finish())
}

pub enum SingleInstanceOutcome {
    Primary(SingleInstanceGuard),
    DuplicateFocused,
    Bypassed,
}

pub struct SingleInstanceGuard {
    #[cfg(target_os = "windows")]
    handle: *mut std::ffi::c_void,
}

// Handle is closed once on Drop at end of `main`; no concurrent sharing occurs.
unsafe impl Send for SingleInstanceGuard {}

impl Drop for SingleInstanceGuard {
    fn drop(&mut self) {
        #[cfg(target_os = "windows")]
        if !self.handle.is_null() {
            unsafe {
                win32::CloseHandle(self.handle);
            }
            self.handle = std::ptr::null_mut();
        }
    }
}

#[cfg(target_os = "windows")]
mod win32 {
    use std::ffi::c_void;

    pub const ERROR_ALREADY_EXISTS: u32 = 183;
    pub const SW_RESTORE: i32 = 9;

    #[link(name = "kernel32")]
    extern "system" {
        pub fn CreateMutexW(
            lp_mutex_attributes: *mut c_void,
            b_initial_owner: i32,
            lp_name: *const u16,
        ) -> *mut c_void;
        pub fn GetLastError() -> u32;
        pub fn CloseHandle(h_object: *mut c_void) -> i32;
    }

    #[link(name = "user32")]
    extern "system" {
        pub fn FindWindowW(lp_class_name: *const u16, lp_window_name: *const u16) -> *mut c_void;
        pub fn IsIconic(h_wnd: *mut c_void) -> i32;
        pub fn ShowWindow(h_wnd: *mut c_void, n_cmd_show: i32) -> i32;
        pub fn SetForegroundWindow(h_wnd: *mut c_void) -> i32;
    }

    pub fn to_wide_null(s: &str) -> Vec<u16> {
        s.encode_utf16().chain(std::iter::once(0)).collect()
    }

    pub fn focus_existing_window() {
        let title = to_wide_null("VAYREN");
        for _ in 0..10 {
            let hwnd = unsafe { FindWindowW(std::ptr::null(), title.as_ptr()) };
            if !hwnd.is_null() {
                unsafe {
                    if IsIconic(hwnd) != 0 {
                        ShowWindow(hwnd, SW_RESTORE);
                    }
                    SetForegroundWindow(hwnd);
                }
                return;
            }
            std::thread::sleep(std::time::Duration::from_millis(50));
        }
    }
}

/// Acquire a per-user Windows single-instance mutex scoped to `data_dir`.
///
/// When another desktop instance already owns the mutex, focuses its `VAYREN`
/// window and returns [`SingleInstanceOutcome::DuplicateFocused`] so the second
/// process exits cleanly without spawning a duplicate Python backend.
pub fn acquire_single_instance(data_dir: &str, argv: &[String]) -> SingleInstanceOutcome {
    if !should_enforce_single_instance(argv) {
        return SingleInstanceOutcome::Bypassed;
    }
    #[cfg(target_os = "windows")]
    {
        let mutex_name = single_instance_mutex_name(data_dir);
        let wide = win32::to_wide_null(&mutex_name);
        let handle = unsafe { win32::CreateMutexW(std::ptr::null_mut(), 0, wide.as_ptr()) };
        if handle.is_null() {
            return SingleInstanceOutcome::Primary(SingleInstanceGuard {
                handle: std::ptr::null_mut(),
            });
        }
        let err = unsafe { win32::GetLastError() };
        if err == win32::ERROR_ALREADY_EXISTS {
            unsafe {
                win32::CloseHandle(handle);
            }
            win32::focus_existing_window();
            return SingleInstanceOutcome::DuplicateFocused;
        }
        SingleInstanceOutcome::Primary(SingleInstanceGuard { handle })
    }
    #[cfg(not(target_os = "windows"))]
    {
        let _ = data_dir;
        SingleInstanceOutcome::Bypassed
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mutex_name_is_stable_and_scoped_by_data_dir() {
        let a1 = single_instance_mutex_name(r"D:\ZerodhaTradingData\");
        let a2 = single_instance_mutex_name(r"d:\zerodhatradingdata");
        let b = single_instance_mutex_name(r"D:\OtherData");
        assert!(a1.starts_with("Local\\VAYREN_Desktop_"));
        assert_eq!(a1, a2);
        assert_ne!(a1, b);
    }

    #[test]
    fn probe_and_multi_instance_flags_bypass_guard() {
        assert!(should_enforce_single_instance(&[]));
        assert!(should_enforce_single_instance(&[
            "--screen".into(),
            "chart".into()
        ]));
        assert!(!should_enforce_single_instance(&["--probe".into()]));
        assert!(!should_enforce_single_instance(&[
            "--allow-multi-instance".into()
        ]));
        assert!(!should_enforce_single_instance(&[
            "--visual-check=lab".into()
        ]));
    }

    #[test]
    fn startup_banner_drops_stale_generations_and_supports_retry() {
        let mut st = StartupBannerState::loading(1, "Starting…");
        assert!(st.visible);
        assert!(!st.is_error);
        assert!(!st.retry_enabled);

        assert!(st.apply_error(1, "backend timeout after 120s"));
        assert!(st.visible);
        assert!(st.is_error);
        assert!(st.retry_enabled);

        // Retry bumps generation to 2 and clears the error banner to loading.
        st = StartupBannerState::loading(2, "Retrying startup…");
        assert!(!st.is_error);
        assert!(!st.retry_enabled);

        // Stale generation 1 result must be ignored after generation 2 started.
        assert!(!st.apply_error(1, "stale failure"));
        assert!(!st.apply_ready(1));
        assert!(st.visible);
        assert!(!st.is_error);

        // Current generation ready dismisses the banner cleanly.
        assert!(st.apply_ready(2));
        assert!(!st.visible);
        assert!(!st.retry_enabled);
    }

    #[test]
    fn shared_backend_fails_honestly_when_empty_and_shutdown_is_safe() {
        let slot = SharedBackend::empty();
        let err = slot.send(BackendCommand::ListSymbols).unwrap_err();
        assert!(err.to_string().contains("Retry"));
        assert!(slot.shutdown_if_present().is_ok());
    }
}
