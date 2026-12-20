use serde::Deserialize;
use serde_json::{Value, json};
use std::io::BufRead;
use std::path::PathBuf;
use std::sync::Mutex;
use std::sync::atomic::{AtomicBool, Ordering};
use tauri::webview::{NewWindowResponse, PageLoadEvent};
use tauri::{Manager, State, WebviewUrl, WebviewWindow, WebviewWindowBuilder, WindowEvent};

#[derive(Default)]
struct Progress {
    snapshot: Mutex<Option<Value>>,
    loaded: AtomicBool,
}

fn hide_progress(window: &WebviewWindow) {
    let _ = window.eval("window.gridStartupVisible?.(false)");
    let _ = window.hide();
    // The first Windows frame may have been shown directly, without changing
    // the window manager's cached visibility flag.
    #[cfg(windows)]
    if let Ok(hwnd) = window.hwnd() {
        use windows_sys::Win32::UI::WindowsAndMessaging::{ShowWindow, SW_HIDE};
        unsafe { ShowWindow(hwnd.0, SW_HIDE); }
    }
}

#[tauri::command]
fn startup_action(window: WebviewWindow, progress: State<'_, Progress>) {
    let snapshot = progress.snapshot.lock().unwrap().clone();
    if snapshot.as_ref().is_some_and(|s| s["terminal"] == true) {
        let _ = window.destroy();
    } else if snapshot.as_ref().is_none_or(|s| s["canCancel"] == true) {
        super::emit(json!({"event":"cancel"}));
    } else {
        hide_progress(&window);
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Update {
    phase: String,
    message: String,
    detail: String,
    elapsed: u64,
    can_cancel: bool,
    terminal: bool,
}

fn paint(window: &WebviewWindow, snapshot: &Value) {
    let _ = window.eval(format!("window.gridStartupUpdate?.({snapshot})"));
}

#[cfg(windows)]
fn round_corners(window: &WebviewWindow) {
    use std::ffi::c_void;
    #[link(name = "dwmapi")]
    unsafe extern "system" {
        fn DwmSetWindowAttribute(hwnd: *mut c_void, attribute: u32, value: *const i32, size: u32) -> i32;
    }
    const DWMWA_WINDOW_CORNER_PREFERENCE: u32 = 33;
    const DWMWCP_ROUND: i32 = 2;
    if let Ok(hwnd) = window.hwnd() {
        // The HWND belongs to this window and DWM copies the preference during the call.
        unsafe { DwmSetWindowAttribute(hwnd.0, DWMWA_WINDOW_CORNER_PREFERENCE, &DWMWCP_ROUND, 4); }
    }
}

pub(super) fn run(profile: PathBuf) -> Result<(), Box<dyn std::error::Error>> {
    tauri::Builder::default()
        .manage(Progress::default())
        .manage(super::FirstFrame::default())
        .invoke_handler(tauri::generate_handler![startup_action, super::frame_ready])
        .setup(move |app| {
            let window = WebviewWindowBuilder::new(app, "startup", WebviewUrl::App("index.html".into()))
                .title("美股網格工作台 · 啟動進度")
                .visible(false).focused(false).background_color(tauri::window::Color(16, 23, 38, 255))
                .decorations(false).shadow(true).maximizable(false)
                .inner_size(760., 510.).min_inner_size(550., 400.).center()
                .data_directory(profile).disable_drag_drop_handler()
                .on_navigation(|url| matches!((url.scheme(), url.host_str()),
                    ("http" | "https", Some("tauri.localhost")) | ("tauri", Some("localhost"))) && url.port().is_none()
                    && matches!(url.path(), "/" | "/index.html"))
                .on_new_window(|_, _| NewWindowResponse::Deny)
                .on_page_load(|w, payload| {
                    if payload.event() == PageLoadEvent::Finished && payload.url().scheme() != "about" {
                        let progress = w.state::<Progress>();
                        let current = progress.snapshot.lock().unwrap();
                        if let Some(snapshot) = current.as_ref() {
                            paint(&w, snapshot);
                        }
                        progress.loaded.store(true, Ordering::Release);
                        drop(current);
                        drop(progress);
                        super::present(w);
                    }
                }).build()?;
            #[cfg(windows)]
            round_corners(&window);
            let view = window.clone();
            window.on_window_event(move |event| {
                if let WindowEvent::CloseRequested { api, .. } = event {
                    if !view.state::<Progress>().snapshot.lock().unwrap().as_ref().is_some_and(|s| s["terminal"] == true) {
                        api.prevent_close();
                        hide_progress(&view);
                    }
                }
            });
            std::thread::spawn(move || {
                for line in std::io::stdin().lock().lines().map_while(Result::ok) {
                    let progress = window.state::<Progress>();
                    if line == "\"activate\"" {
                        if !window.state::<super::FirstFrame>().shown.load(Ordering::Acquire) { continue; }
                        let _ = window.show();
                        let _ = window.unminimize();
                        let _ = window.set_focus();
                        let _ = window.eval("window.gridStartupVisible?.(true)");
                        continue;
                    }
                    let Ok(update) = serde_json::from_str::<Update>(&line) else { continue };
                    let snapshot = json!({"phase":update.phase,"message":update.message,"detail":update.detail,
                        "elapsed":update.elapsed,"canCancel":update.can_cancel,"terminal":update.terminal});
                    let mut current = progress.snapshot.lock().unwrap();
                    *current = Some(snapshot.clone());
                    if progress.loaded.load(Ordering::Acquire) { paint(&window, &snapshot); }
                    drop(current);
                    if update.terminal && window.state::<super::FirstFrame>().shown.load(Ordering::Acquire)
                        && !window.is_visible().unwrap_or(true) {
                        let _ = window.show();
                        let _ = window.eval("window.gridStartupVisible?.(true)");
                    }
                }
                let terminal = window.state::<Progress>().snapshot.lock().unwrap().as_ref().is_some_and(|s| s["terminal"] == true);
                if !terminal { let _ = window.destroy(); }
            });
            Ok(())
        })
        .run(tauri::generate_context!())?;
    Ok(())
}
