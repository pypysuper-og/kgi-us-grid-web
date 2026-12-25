#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde::Deserialize;
use serde_json::{Value, json};
use std::io::{BufRead, Write};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{OnceLock, mpsc};
use tauri::webview::{DownloadEvent, NewWindowResponse, PageLoadEvent};
use tauri::{Manager, State, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder, WindowEvent};
#[cfg(windows)]
mod preview;
mod startup;

#[derive(Default)]
struct CloseState(AtomicBool);

#[derive(Default)]
struct FirstFrame {
    ready: OnceLock<mpsc::SyncSender<()>>,
    shown: AtomicBool,
}

#[tauri::command]
fn frame_ready(frame: State<'_, FirstFrame>) {
    if let Some(sender) = frame.ready.get() { let _ = sender.try_send(()); }
}

// WebView2 may finish navigating before it has painted any text. Leave the
// previous surface in place until the first frame, without holding up setup.
fn present(window: WebviewWindow) {
    let (sender, receiver) = mpsc::sync_channel(1);
    if window.state::<FirstFrame>().ready.set(sender).is_err() { return; }
    let observing = window.eval(r#"(() => {
        const ready = () => window.__TAURI_INTERNALS__.invoke('frame_ready');
        if (performance.getEntriesByName('first-contentful-paint').length) return ready();
        if (!window.PerformanceObserver?.supportedEntryTypes?.includes('paint')) return ready();
        const observer = new PerformanceObserver(list => {
            if (list.getEntriesByName('first-contentful-paint').length) {
                observer.disconnect();
                ready();
            }
        });
        observer.observe({ type: 'paint', buffered: true });
    })()"#).is_ok();
    std::thread::spawn(move || {
        // A background or older WebView may suppress paint notifications.
        if observing { let _ = receiver.recv_timeout(std::time::Duration::from_secs(5)); }
        let view = window.clone();
        let _ = window.run_on_main_thread(move || {
            #[cfg(windows)]
            let presented = view.label() == "startup" && preview::show_progress(&view);
            #[cfg(not(windows))]
            let presented = false;
            if !presented && view.show().is_err() { return; }
            view.state::<FirstFrame>().shown.store(true, Ordering::Release);
            #[cfg(windows)]
            if view.label() == "startup" { preview::dismiss(); }
            emit(json!({"event":"loaded"}));
        });
    });
}

#[derive(Deserialize)]
#[serde(tag = "action", rename_all = "snake_case")]
enum HostMessage {
    Eval { script: String },
    Activate,
    Complete { orders: Vec<Value> },
    ConfirmLoadingClose,
}

fn emit(value: Value) {
    let mut output = std::io::stdout().lock();
    let _ = writeln!(output, "{value}");
    let _ = output.flush();
}

fn download(webview: tauri::Webview, event: DownloadEvent<'_>) -> bool {
    match event {
        DownloadEvent::Requested { destination, .. } => {
            let name = destination.file_name().unwrap_or_default().to_string_lossy();
            let Some(path) = rfd::FileDialog::new().set_parent(&webview.window()).set_file_name(name.as_ref()).save_file() else { return false };
            *destination = path;
        }
        DownloadEvent::Finished { success, .. } => {
            emit(json!({"event":"download_finished","success":success}));
        }
        _ => {}
    }
    true
}

struct LabWindow {
    url: Url,
    profile: std::path::PathBuf,
}

// Creating a second WebView2 must not block the main window's event loop.
// Only the main window has this command. The caller cannot supply a URL or path.
#[tauri::command]
async fn open_lab(window: WebviewWindow) -> Result<(), String> {
    let app = window.app_handle();
    if window.label() != "main" || app.state::<CloseState>().0.load(Ordering::Acquire) {
        return Err("工作台正在結束".into());
    }
    let lab = if let Some(existing) = app.get_webview_window("lab") {
        existing
    } else {
        let config = app.state::<LabWindow>();
        let allowed = config.url.clone();
        WebviewWindowBuilder::new(app, "lab", WebviewUrl::External(allowed.clone()))
            .title("美股網格實驗室 ｜ Grid Lab")
            .inner_size(1320.0, 880.0).min_inner_size(720.0, 540.0)
            .background_color(tauri::window::Color(18, 18, 18, 255))
            .data_directory(config.profile.clone()).incognito(true)
            .zoom_hotkeys_enabled(true).disable_drag_drop_handler()
            .on_navigation(move |url| url == &allowed)
            .on_new_window(|url, _| {
                if url.scheme() == "https" {
                    emit(json!({"event":"external_link","url":url.as_str()}));
                }
                NewWindowResponse::Deny
            })
            .on_download(download)
            .build().map_err(|_| "實驗室視窗無法開啟".to_string())?
    };
    if app.state::<CloseState>().0.load(Ordering::Acquire) {
        let _ = lab.close();
        return Err("工作台正在結束".into());
    }
    lab.show().and_then(|_| lab.unminimize()).and_then(|_| lab.set_focus())
        .map_err(|_| "無法切換至實驗室".to_string())
}

#[tauri::command]
fn close_completed_window(
    window: WebviewWindow,
    state: State<'_, CloseState>,
) -> Result<(), String> {
    if !state.0.load(Ordering::Acquire) {
        return Err("尚未確認後端完成收尾".into());
    }
    window.close().map_err(|_| "視窗未能關閉".into())
}

fn loopback_url(value: &str) -> Result<Url, &'static str> {
    let url = Url::parse(value).map_err(|_| "invalid workbench URL")?;
    if url.scheme() != "http"
        || url.host_str() != Some("127.0.0.1")
        || url.port().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.path() != "/"
        || url.query().is_some()
        || url.fragment().is_some()
    {
        return Err("only the selected loopback workbench is allowed");
    }
    Ok(url)
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut args = std::env::args().skip(1);
    let mode = args.next().ok_or("start with start.vbs")?;
    #[cfg(windows)]
    if mode == "--startup-preview" {
        preview::run();
        return Ok(());
    }
    if mode == "--startup-progress" {
        return startup::run(args.next().ok_or("missing startup webview directory")?.into());
    }
    let url = loopback_url(&mode)?;
    let profile = args.next().ok_or("missing webview data directory")?;
    let origin = url.origin();
    let initialization = format!(
        "if(location.origin==={}){{window.__GRID_DESKTOP__=true;window.gridDesktop={{openLab:()=>window.__TAURI_INTERNALS__.invoke('open_lab'),closeCompletedWindow:()=>window.__TAURI_INTERNALS__.invoke('close_completed_window')}};}}",
        serde_json::to_string(&url.origin().ascii_serialization())?
    );
    tauri::Builder::default()
        .manage(CloseState::default())
        .manage(LabWindow { url: url.join("lab")?, profile: std::path::PathBuf::from(&profile) })
        .manage(FirstFrame::default())
        .invoke_handler(tauri::generate_handler![close_completed_window, frame_ready, open_lab])
        .setup(move |app| {
            let window = WebviewWindowBuilder::new(app, "main", WebviewUrl::External(url))
                .title("美股網格工作台")
                .visible(false).background_color(tauri::window::Color(0, 0, 0, 255))
                .inner_size(1440.0, 900.0).min_inner_size(900.0, 650.0)
                .data_directory(profile.into()).incognito(true)
                .zoom_hotkeys_enabled(true).disable_drag_drop_handler()
                .initialization_script(initialization)
                .on_navigation(move |url| {
                    if url.origin() == origin { return true; }
                    if matches!(url.scheme(), "http" | "https") {
                        emit(json!({"event":"external_link","url":url.as_str()}));
                    }
                    false
                })
                .on_new_window(|url, _| {
                    if matches!(url.scheme(), "http" | "https") {
                        emit(json!({"event":"external_link","url":url.as_str()}));
                    }
                    NewWindowResponse::Deny
                })
                .on_page_load(move |window, payload| {
                    if payload.event() == PageLoadEvent::Finished && payload.url().scheme() != "about" {
                        present(window);
                    }
                })
                .on_download(download)
                .build()?;
            let handle = app.handle().clone();
            window.on_window_event(move |event| match event {
                WindowEvent::CloseRequested { api, .. } => {
                    if !handle.state::<CloseState>().0.load(Ordering::Acquire) {
                        api.prevent_close(); emit(json!({"event":"closing"}));
                    }
                }
                WindowEvent::Resized(_) => {
                    if let Some(window) = handle.get_webview_window("main") {
                        emit(json!({"event":"visibility","hidden":window.is_minimized().unwrap_or(false)}));
                    }
                }
                WindowEvent::Destroyed => {
                    if let Some(lab) = handle.get_webview_window("lab") {
                        let _ = lab.close();
                    }
                }
                _ => {}
            });
            let handle = app.handle().clone();
            std::thread::spawn(move || {
                for line in std::io::stdin().lock().lines() {
                    let Ok(line) = line else { break };
                    let Ok(message) = serde_json::from_str::<HostMessage>(&line) else { continue };
                    let Some(window) = handle.get_webview_window("main") else { break };
                    match message {
                        HostMessage::Eval { script } => { let _ = window.eval(&script); }
                        HostMessage::Activate => {
                            let _ = window.show(); let _ = window.unminimize(); let _ = window.set_focus();
                        }
                        HostMessage::Complete { orders } => {
                            handle.state::<CloseState>().0.store(true, Ordering::Release);
                            if orders.is_empty() { let _ = window.close(); }
                            else { let _ = window.eval(&format!("window.completeDesktopShutdown({})", json!(orders))); }
                        }
                        HostMessage::ConfirmLoadingClose => {
                            if rfd::MessageDialog::new().set_title("確認結束程式")
                                .set_description("畫面仍在載入。要停止工作台並結束嗎？既有委託會保留。")
                                .set_buttons(rfd::MessageButtons::YesNo).show() == rfd::MessageDialogResult::Yes {
                                emit(json!({"event":"loading_close_confirmed"}));
                            }
                        }
                    }
                }
                // Parent death leaves a visible diagnosis; no new trading engine is spawned.
                handle.state::<CloseState>().0.store(true, Ordering::Release);
                if let Some(window) = handle.get_webview_window("main") {
                    let _ = window.eval("document.getElementById('notice').textContent='引擎連線已結束，請保留紀錄並查核。'");
                }
            });
            Ok(())
        })
        .run(tauri::generate_context!())?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_the_selected_loopback_root_is_allowed() {
        assert!(loopback_url("http://127.0.0.1:49152/").is_ok());
        for url in [
            "http://example.com:49152/",
            "http://127.0.0.1/",
            "file:///app.html",
            "http://user@127.0.0.1:49152/",
            "http://127.0.0.1:49152/api/session",
        ] {
            assert!(loopback_url(url).is_err(), "{url}");
        }
    }
}
