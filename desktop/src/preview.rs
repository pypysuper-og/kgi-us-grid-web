//! A short-lived first frame while PowerShell and WebView2 start.
//! No runtime access, input, or ownership of the actual startup process.
use std::ptr::{null, null_mut};
use std::sync::OnceLock;
use std::time::{Duration, Instant};
use windows_sys::Win32::{
    Foundation::{CloseHandle, HWND, LPARAM, LRESULT, RECT, WAIT_OBJECT_0, WAIT_TIMEOUT, WPARAM},
    Graphics::Gdi::*,
    System::{
        LibraryLoader::GetModuleHandleW,
        Threading::{CreateEventW, EVENT_MODIFY_STATE, OpenEventW, SetEvent},
    },
    UI::{HiDpi::*, WindowsAndMessaging::*},
};
use windows_sys::core::w;

const WIDTH: i32 = 336;
const HEIGHT: i32 = 116;
const LIFETIME: Duration = Duration::from_secs(20);
static ANIMATION: OnceLock<Instant> = OnceLock::new();

fn px(value: i32) -> i32 {
    // Windows also supplies virtualized 96 dpi values for a DPI-unaware caller.
    (value * unsafe { GetDpiForSystem() } as i32 + 48) / 96
}

fn rect(left: i32, top: i32, right: i32, bottom: i32) -> RECT {
    RECT {
        left: px(left),
        top: px(top),
        right: px(right),
        bottom: px(bottom),
    }
}

fn draw(hwnd: HWND) {
    // All GDI handles are thread-local to this paint. Restore selected objects
    // before releasing them; the stock DC brush belongs to Windows.
    unsafe {
        let mut ps = PAINTSTRUCT::default();
        let dc = BeginPaint(hwnd, &mut ps);
        let brush = GetStockObject(DC_BRUSH);
        let fill = |r: RECT, rgb: u32| {
            SetDCBrushColor(dc, rgb.swap_bytes() >> 8);
            FillRect(dc, &r, brush);
        };
        if ps.rcPaint.top < px(90) {
            fill(rect(0, 0, WIDTH, HEIGHT), 0x101726);
            fill(rect(28, 41, 35, 66), 0xb6c1ff);
            fill(rect(40, 33, 47, 66), 0xc9d4ff);
            fill(rect(52, 25, 59, 66), 0xa8ddd8);
            SetBkMode(dc, TRANSPARENT as i32);
            for (text, y, size, weight, color) in [
                (w!("美股網格工作台"), 18, 20, 700, 0xfff3ef),
                (w!("正在啟動…"), 50, 14, 400, 0xcdb4a6),
            ] {
                let font = CreateFontW(
                    -px(size),
                    0,
                    0,
                    0,
                    weight,
                    0,
                    0,
                    0,
                    DEFAULT_CHARSET as u32,
                    0,
                    0,
                    CLEARTYPE_QUALITY as u32,
                    0,
                    w!("Microsoft JhengHei UI"),
                );
                let old = SelectObject(dc, font);
                SetTextColor(dc, color);
                DrawTextW(
                    dc,
                    text,
                    -1,
                    &mut rect(80, y, WIDTH - 20, y + size + 8),
                    DT_SINGLELINE | DT_VCENTER,
                );
                SelectObject(dc, old);
                DeleteObject(font);
            }
        }
        // Only the narrow track is invalidated on animation frames.
        let track = rect(28, 90, WIDTH - 28, 93);
        fill(track, 0x394761);
        let span = track.right - track.left;
        // WM_PAINT can be synthesized with no input timestamp. Use a monotonic
        // clock even when the pointer and keyboard are entirely idle.
        if let Some(start) = ANIMATION.get() {
            IntersectClipRect(dc, track.left, track.top, track.right, track.bottom);
            let offset = (start.elapsed().as_millis() % 1550) as i32;
            let radius = px(76);
            let center = track.left - radius + (span + 2 * radius) * ((offset + 350) % 1550) / 1550;
            let vertex = |x, y, rgb: u32| TRIVERTEX {
                x,
                y,
                Red: ((rgb >> 16) as u16) << 8,
                Green: ((rgb >> 8) as u16) << 8,
                Blue: (rgb as u16) << 8,
                Alpha: 0,
            };
            let vertices = [
                vertex(center - radius, track.top, 0x394761),
                vertex(center, track.bottom, 0xc7f4ff),
                vertex(center, track.top, 0xc7f4ff),
                vertex(center + radius, track.bottom, 0x394761),
            ];
            let panels = [
                GRADIENT_RECT {
                    UpperLeft: 0,
                    LowerRight: 1,
                },
                GRADIENT_RECT {
                    UpperLeft: 2,
                    LowerRight: 3,
                },
            ];
            GdiGradientFill(
                dc,
                vertices.as_ptr(),
                4,
                panels.as_ptr().cast(),
                2,
                GRADIENT_FILL_RECT_H,
            );
        } else {
            fill(track, 0x9edfd8);
        }
        EndPaint(hwnd, &ps);
    }
}

unsafe extern "system" fn procedure(hwnd: HWND, msg: u32, wp: WPARAM, lp: LPARAM) -> LRESULT {
    match msg {
        WM_PAINT => {
            draw(hwnd);
            0
        }
        WM_DESTROY => {
            unsafe {
                PostQuitMessage(0);
            }
            0
        }
        _ => unsafe { DefWindowProcW(hwnd, msg, wp, lp) },
    }
}

fn event_name() -> Option<Vec<u16>> {
    let id = std::env::var("KGI_GRID_PREVIEW").ok()?;
    if !(8..=32).contains(&id.len()) || !id.bytes().all(|c| c.is_ascii_alphanumeric()) {
        return None;
    }
    Some(
        format!("Local\\KGI.USGrid.preview.{id}\0")
            .encode_utf16()
            .collect(),
    )
}

// Place the first frame without taking keyboard focus. Windows can leave a
// background process below the foreground app even when it requests HWND_TOP.
// Change bands while hidden and reveal it as an ordinary window in one turn.
unsafe fn show_first(hwnd: HWND) -> bool {
    const FLAGS: u32 = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOOWNERZORDER;
    unsafe {
        if SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, FLAGS) != 0 {
            if SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, FLAGS | SWP_SHOWWINDOW) != 0 {
                return true;
            }
            // Keep the ordinary fallback out of the topmost band, too.
            SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, FLAGS);
        }
        SetWindowPos(hwnd, HWND_TOP, 0, 0, 0, 0, FLAGS | SWP_SHOWWINDOW) != 0
    }
}

pub(super) fn show_progress(window: &tauri::WebviewWindow) -> bool {
    let Ok(handle) = window.hwnd() else { return false };
    unsafe {
        // The preview's current position already reflects any window the
        // user brought forward while WebView2 loaded. Replace only our own
        // preview, then let dismiss() remove it after the first paint.
        if let Some(name) = event_name() {
            let preview = FindWindowW(name.as_ptr(), null());
            if !preview.is_null() && IsWindowVisible(preview) != 0
                && GetWindowLongW(preview, GWL_EXSTYLE) as u32 & WS_EX_TOPMOST == 0
                && SetWindowPos(handle.0, preview, 0, 0, 0, 0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOOWNERZORDER | SWP_SHOWWINDOW) != 0
            {
                return true;
            }
        }
        show_first(handle.0)
    }
}

// PowerShell may be busy extracting packages. Hand off directly when the
// first progress frame appears, even if the launcher isn't reading its pipe.
pub(super) fn dismiss() {
    let Some(name) = event_name() else { return };
    unsafe {
        let event = OpenEventW(EVENT_MODIFY_STATE, 0, name.as_ptr());
        if !event.is_null() {
            SetEvent(event);
            CloseHandle(event);
        }
    }
}

pub(super) fn run() {
    let Some(name) = event_name() else { return };
    // The launcher signals only this invocation. A failed script host cannot
    // leave an orphan window behind, and the preview never gates the launcher.
    unsafe {
        SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
        let event = CreateEventW(null(), 1, 0, name.as_ptr());
        if event.is_null() {
            return;
        }
        let class = WNDCLASSW {
            hInstance: GetModuleHandleW(null()),
            lpfnWndProc: Some(procedure),
            lpszClassName: name.as_ptr(),
            hCursor: LoadCursorW(null_mut(), IDC_ARROW),
            ..Default::default()
        };
        if RegisterClassW(&class) != 0 {
            let hwnd = CreateWindowExW(
                WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
                class.lpszClassName,
                w!("美股網格工作台 · 正在啟動"),
                WS_POPUP,
                (GetSystemMetrics(SM_CXSCREEN) - px(WIDTH)) / 2,
                (GetSystemMetrics(SM_CYSCREEN) - px(HEIGHT)) / 2,
                px(WIDTH),
                px(HEIGHT),
                null_mut(),
                null_mut(),
                class.hInstance,
                null(),
            );
            if !hwnd.is_null() {
                let mut animate: i32 = 1;
                SystemParametersInfoW(
                    SPI_GETCLIENTAREAANIMATION,
                    0,
                    (&mut animate as *mut i32).cast(),
                    0,
                );
                let start = Instant::now();
                if animate != 0 {
                    let _ = ANIMATION.set(start);
                }
                if !show_first(hwnd) {
                    ShowWindow(hwnd, SW_SHOWNOACTIVATE);
                }
                UpdateWindow(hwnd);
                let mut msg = MSG::default();
                'display: while start.elapsed() < LIFETIME {
                    let wait = if animate != 0 {
                        32
                    } else {
                        LIFETIME.saturating_sub(start.elapsed()).as_millis() as u32
                    };
                    match MsgWaitForMultipleObjects(1, &event, 0, wait, QS_ALLINPUT) {
                        WAIT_TIMEOUT => {
                            InvalidateRect(hwnd, &rect(28, 90, WIDTH - 28, 93), 0);
                            UpdateWindow(hwnd);
                        }
                        n if n == WAIT_OBJECT_0 + 1 => {
                            while PeekMessageW(&mut msg, null_mut(), 0, 0, PM_REMOVE) != 0 {
                                if msg.message == WM_QUIT {
                                    break 'display;
                                }
                                DispatchMessageW(&msg);
                            }
                        }
                        _ => break,
                    }
                }
                DestroyWindow(hwnd);
            }
        }
        CloseHandle(event);
    }
}
