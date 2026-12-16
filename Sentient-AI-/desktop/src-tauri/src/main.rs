//! The Crawler AI desktop app: one instance, the tray, and the app's window rules.
//!
//! Launching opens Crawler AI when it is installed and answering, otherwise the setup/status
//! window (see windows.rs for the two windows and their trust levels). Closing a window hides
//! it (the tray icon stays); Quit exits the app and leaves the Docker stack running, or stops
//! the native one (a Mac release build, where Crawler AI runs as the app's own processes). A second launch
//! focuses the running app instead of starting another one. Option+Space (Cmd+Shift+Space when
//! another app holds it) toggles Quick Ask, a floating chat panel, from any app. The Crawler
//! buddy (buddy.rs) floats at the screen's edge showing what Crawler is doing.
//!
//! Why it exists: the library holds everything testable; this binary adds the parts that only
//! make sense in a running app — plugins, the tray, the update check and the event loop.

// Release builds on Windows must not open a console window next to the app.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

#[cfg(test)]
mod acl_tests;
mod tray;

use crawler_ai_desktop::{buddy, commands, windows};
use tauri::{AppHandle, WindowEvent};
use tauri_plugin_global_shortcut::{Code, GlobalShortcutExt, Modifiers, Shortcut, ShortcutState};

fn main() {
    let builder = tauri::Builder::default()
        // Registered first: a second launch hands over to this process and exits before
        // anything else in it starts.
        .plugin(tauri_plugin_single_instance::init(|app, _argv, _cwd| {
            windows::show_main_window(app)
        }))
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_dialog::init())
        // Registered from Rust only: no window is granted the plugin's commands.
        .plugin(
            tauri_plugin_global_shortcut::Builder::new()
                .with_handler(|app, _shortcut, event| {
                    if event.state() == ShortcutState::Pressed {
                        windows::toggle_quick_ask(app);
                    }
                })
                .build(),
        );

    commands::register(builder)
        .setup(|app| {
            let handle = app.handle();
            let hotkey = register_quick_ask_hotkey(handle);
            tray::create(handle, hotkey.map(|h| h.to_string()))?;
            commands::supervise_backend(handle);
            buddy::watch_hover(handle);
            if commands::is_native(handle)
                && commands::is_installed(handle)
                && !windows::crawler_is_up()
            {
                // Mac: opening the app starts Crawler AI; it opens once it answers.
                if let Err(err) = windows::show_setup_window(handle) {
                    eprintln!("crawler-ai: could not open a window: {err}");
                }
                commands::start_then_open(handle);
            } else {
                windows::show_main_window(handle);
            }
            Ok(())
        })
        .on_window_event(|window, event| match event {
            // Closing hides to the tray; only Quit ends the app.
            WindowEvent::CloseRequested { api, .. } => {
                api.prevent_close();
                let _ = window.hide();
            }
            // Quick Ask is a popover: switching to another app dismisses it.
            WindowEvent::Focused(false) if window.label() == windows::QUICK_ASK_WINDOW => {
                let _ = window.hide();
            }
            // The buddy was dragged: it comes back there next time.
            WindowEvent::Moved(position) if window.label() == buddy::BUDDY_WINDOW => {
                buddy::moved(*position);
            }
            _ => {}
        })
        .build(tauri::generate_context!())
        .expect("Crawler AI failed to start")
        .run(|app, event| match event {
            // Clicking the Dock icon while every window is hidden brings the app back (the
            // buddy and Quick Ask float over other apps and do not count).
            #[cfg(target_os = "macos")]
            tauri::RunEvent::Reopen { .. } if !windows::main_window_showing(app) => {
                windows::show_main_window(app)
            }
            // The native (Mac) stack is the app's own processes: Quit stops it.
            tauri::RunEvent::Exit => commands::stop_native_on_exit(app),
            _ => {}
        });
}

/// Quick Ask's global hotkey: Option+Space, or Cmd+Shift+Space when another app holds that.
/// Returns the one registered, which the tray menu shows next to "Quick Ask".
fn register_quick_ask_hotkey(app: &AppHandle) -> Option<Shortcut> {
    [
        Shortcut::new(Some(Modifiers::ALT), Code::Space),
        Shortcut::new(Some(Modifiers::SUPER | Modifiers::SHIFT), Code::Space),
    ]
    .into_iter()
    .find(|&hotkey| match app.global_shortcut().register(hotkey) {
        Ok(()) => true,
        Err(err) => {
            eprintln!("crawler-ai: could not register {hotkey} for Quick Ask: {err}");
            false
        }
    })
}
