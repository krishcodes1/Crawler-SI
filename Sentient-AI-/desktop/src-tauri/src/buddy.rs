//! The Crawler buddy: a small always-on-top pill at the edge of the screen with Crawler's worm
//! and one line on what it is doing (the web app's /buddy page), and the card with what it is
//! watching and its last steps (/buddy?peek=1) that shows while the pointer rests on the pill.
//!
//! Why it exists: an owner who texts or emails Crawler a task must be able to see, without
//! opening anything, that Crawler is alive and what it is doing. The pill shows once Crawler
//! AI opens, unless the owner turned it off in the tray ("Show Crawler buddy"); it remembers
//! where it was dragged. Neither window takes focus, both are hidden from screen capture, and
//! both stay on screen when Quick Ask hands the keyboard back by hiding the app. A link in
//! either opens Crawler AI's main window (windows.rs, `Nav::OpenInApp`); the pill's only IPC
//! is being dragged by its worm (capabilities/buddy.json).
//!
//! The card is a window of its own because a page cannot see the pointer over a window that
//! never takes focus (WebKit tracks hover in the key window only): a thread here watches the
//! pointer instead.

use std::fs;
use std::path::PathBuf;
use std::time::Duration;

use serde::{Deserialize, Serialize};
use tauri::webview::PageLoadEvent;
use tauri::{
    AppHandle, Manager, PhysicalPosition, Runtime, Url, WebviewUrl, WebviewWindow,
    WebviewWindowBuilder,
};

use crate::windows::{self, Nav};

/// Label of the buddy pill; its only capability is capabilities/buddy.json.
pub const BUDDY_WINDOW: &str = "buddy";
/// Label of the buddy's card; in no capability.
pub const BUDDY_PEEK_WINDOW: &str = "buddy-peek";
const BUDDY_PATH: &str = "buddy";
const PEEK_PATH: &str = "buddy?peek=1";
/// Logical sizes: a 52px pill and a card, each inside a 6px transparent margin.
const BUDDY_SIZE: (f64, f64) = (304.0, 64.0);
const PEEK_SIZE: (f64, f64) = (304.0, 244.0);
/// Gap between the pill and the screen's edge (and the Dock), in logical pixels.
const MARGIN: f64 = 16.0;
const HOVER_POLL: Duration = Duration::from_millis(150);
/// Polls the pointer must rest on the pill before the card shows (so passing over it does not).
const HOVER_POLLS_TO_SHOW: u8 = 2;

/// What the owner chose: the pill on or off, and where they dragged it (physical pixels).
#[derive(Debug, Default, Clone, PartialEq, Eq, Serialize, Deserialize)]
struct Prefs {
    #[serde(default)]
    hidden: bool,
    #[serde(default)]
    position: Option<(i32, i32)>,
}

/// `<data>/Crawler AI/buddy.json`, beside the stack folder.
fn prefs_path() -> Option<PathBuf> {
    let root = crate::platform::default_stack_root().ok()?;
    Some(root.parent()?.join("buddy.json"))
}

fn load() -> Prefs {
    prefs_path()
        .and_then(|path| fs::read(path).ok())
        .and_then(|bytes| serde_json::from_slice(&bytes).ok())
        .unwrap_or_default()
}

fn save(prefs: &Prefs) {
    let Some(path) = prefs_path() else { return };
    if load() == *prefs {
        return;
    }
    let written = path
        .parent()
        .map_or(Ok(()), fs::create_dir_all)
        .and_then(|()| fs::write(&path, serde_json::to_vec(prefs).unwrap_or_default()));
    if let Err(err) = written {
        eprintln!("crawler-ai: could not save the buddy's settings: {err}");
    }
}

/// Is the pill on? (The tray's "Show Crawler buddy" check.)
pub fn enabled() -> bool {
    !load().hidden
}

/// Shows the pill (creating it on first use) unless the owner turned it off. Called whenever
/// Crawler AI's window opens, so it appears once Crawler AI answers.
pub fn show_unless_hidden<R: Runtime>(app: &AppHandle<R>) {
    let prefs = load();
    if prefs.hidden {
        return;
    }
    let result = match app.get_webview_window(BUDDY_WINDOW) {
        Some(buddy) => buddy.show(),
        // Shown once its page has loaded (`build`), so it never flashes an empty square; the
        // card loads now, hidden, so it is ready the first time the pointer rests on the pill.
        None => build(app, BUDDY_WINDOW, BUDDY_PATH, BUDDY_SIZE)
            .and_then(|buddy| place(&buddy, prefs.position))
            .and_then(|()| match app.get_webview_window(BUDDY_PEEK_WINDOW) {
                Some(_) => Ok(()),
                None => build(app, BUDDY_PEEK_WINDOW, PEEK_PATH, PEEK_SIZE).map(drop),
            }),
    };
    if let Err(err) = result {
        eprintln!("crawler-ai: could not show the Crawler buddy: {err}");
    }
}

/// The tray's "Show Crawler buddy": turns the pill off or back on, and remembers it.
pub fn toggle<R: Runtime>(app: &AppHandle<R>) {
    let mut prefs = load();
    prefs.hidden = !prefs.hidden;
    save(&prefs);
    if !prefs.hidden {
        if crate::commands::is_installed(app) && windows::crawler_is_up() {
            show_unless_hidden(app);
        }
        return;
    }
    for label in [BUDDY_WINDOW, BUDDY_PEEK_WINDOW] {
        if let Some(window) = app.get_webview_window(label) {
            let _ = window.hide();
        }
    }
}

/// The pill was dragged: remember where (main.rs, `WindowEvent::Moved`).
pub fn moved(position: PhysicalPosition<i32>) {
    let mut prefs = load();
    prefs.position = Some((position.x, position.y));
    save(&prefs);
}

fn build<R: Runtime>(
    app: &AppHandle<R>,
    label: &str,
    path: &str,
    (width, height): (f64, f64),
) -> tauri::Result<WebviewWindow<R>> {
    let url = Url::parse(windows::CRAWLER_URL)
        .and_then(|base| base.join(path))
        .expect("the buddy URL is valid");
    let nav_app = app.clone();
    let popup_app = app.clone();
    let window = WebviewWindowBuilder::new(app, label, WebviewUrl::External(url))
        // "Crawler AI …", so the backend's own-window check (computer/rules.py) matches it.
        .title("Crawler AI Buddy")
        .inner_size(width, height)
        .resizable(false)
        .decorations(false)
        .transparent(true)
        .shadow(false)
        .always_on_top(true)
        .visible_on_all_workspaces(true)
        .skip_taskbar(true)
        .focusable(false)
        .focused(false)
        .accept_first_mouse(true)
        .content_protected(true)
        .visible(false)
        .on_navigation(move |url| windows::follow(&nav_app, url, nav(url)))
        .on_new_window(move |url, _| windows::open_popup_in_browser(&popup_app, &url))
        .on_page_load(|window, payload| {
            if window.label() == BUDDY_WINDOW
                && payload.event() == PageLoadEvent::Finished
                && enabled()
            {
                let _ = window.show();
            }
        })
        .build()?;
    #[cfg(target_os = "macos")]
    stay_when_app_hides(&window);
    Ok(window)
}

/// Navigations in the pill and its card: their own page stays; any other page of Crawler AI (a
/// click on the pill) opens in the main window; the rest is handled as in the main window.
fn nav(url: &Url) -> Nav {
    match (windows::is_crawler(url), url.path()) {
        (true, "/buddy") => Nav::Stay,
        (true, _) => Nav::OpenInApp,
        (false, _) => windows::external_nav(url),
    }
}

/// Where the owner left the pill, if that is still on a screen; otherwise the bottom-right
/// corner of the main screen, above the Dock.
fn place<R: Runtime>(buddy: &WebviewWindow<R>, saved: Option<(i32, i32)>) -> tauri::Result<()> {
    let size = buddy.outer_size()?;
    let size = (size.width, size.height);
    let areas: Vec<Rect> = buddy
        .available_monitors()?
        .iter()
        .map(|m| Rect::of(*m.work_area()))
        .collect();
    if let Some(saved) = saved.filter(|&pos| on_a_screen(pos, size, &areas)) {
        return buddy.set_position(PhysicalPosition::new(saved.0, saved.1));
    }
    let Some(monitor) = buddy.primary_monitor()? else {
        return Ok(());
    };
    let margin = (MARGIN * monitor.scale_factor()) as i32;
    let (x, y) = corner(Rect::of(*monitor.work_area()), size, margin);
    buddy.set_position(PhysicalPosition::new(x, y))
}

/// Watches the pointer for as long as the app runs: resting on the pill shows the card next
/// to it; leaving both hides it. Started once from main.rs.
pub fn watch_hover<R: Runtime>(app: &AppHandle<R>) {
    let app = app.clone();
    std::thread::spawn(move || {
        let mut hover = Hover::default();
        loop {
            std::thread::sleep(HOVER_POLL);
            if let Err(err) = hover.poll(&app) {
                eprintln!("crawler-ai: the buddy's card: {err}");
                std::thread::sleep(Duration::from_secs(5));
            }
        }
    });
}

#[derive(Default)]
struct Hover {
    /// Polls in a row with the pointer on a still pill.
    resting: u8,
    /// Where the pill was at the last poll: a moving pill (being dragged) shows no card.
    last: Option<(i32, i32)>,
}

impl Hover {
    fn poll<R: Runtime>(&mut self, app: &AppHandle<R>) -> tauri::Result<()> {
        let peek = app.get_webview_window(BUDDY_PEEK_WINDOW);
        let peek_shown = match &peek {
            Some(peek) => peek.is_visible()?,
            None => false,
        };
        let buddy = match app.get_webview_window(BUDDY_WINDOW) {
            Some(buddy) if buddy.is_visible()? => buddy,
            _ => {
                self.resting = 0;
                return match peek {
                    Some(peek) if peek_shown => peek.hide(),
                    _ => Ok(()),
                };
            }
        };
        let cursor = buddy.cursor_position()?;
        let point = (cursor.x as i32, cursor.y as i32);
        let pill = Rect::of_window(&buddy)?;
        let still = self.last.replace((pill.x, pill.y)) == Some((pill.x, pill.y));
        self.resting = if pill.contains(point) && still {
            self.resting.saturating_add(1)
        } else {
            0
        };
        match peek {
            Some(peek) if peek_shown => {
                if !still || !(pill.contains(point) || Rect::of_window(&peek)?.contains(point)) {
                    peek.hide()?;
                }
                Ok(())
            }
            _ if self.resting >= HOVER_POLLS_TO_SHOW => show_peek(app, &buddy, pill),
            _ => Ok(()),
        }
    }
}

fn show_peek<R: Runtime>(
    app: &AppHandle<R>,
    buddy: &WebviewWindow<R>,
    pill: Rect,
) -> tauri::Result<()> {
    let peek = match app.get_webview_window(BUDDY_PEEK_WINDOW) {
        Some(peek) => peek,
        None => build(app, BUDDY_PEEK_WINDOW, PEEK_PATH, PEEK_SIZE)?,
    };
    let size = peek.outer_size()?;
    if let Some(monitor) = buddy.current_monitor()? {
        let (x, y) = peek_origin(
            pill,
            (size.width, size.height),
            Rect::of(*monitor.work_area()),
        );
        peek.set_position(PhysicalPosition::new(x, y))?;
    }
    peek.show()
}

/// A screen rectangle in physical pixels.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Rect {
    x: i32,
    y: i32,
    width: u32,
    height: u32,
}

impl Rect {
    fn of(area: tauri::PhysicalRect<i32, u32>) -> Self {
        Rect {
            x: area.position.x,
            y: area.position.y,
            width: area.size.width,
            height: area.size.height,
        }
    }

    fn of_window<R: Runtime>(window: &WebviewWindow<R>) -> tauri::Result<Self> {
        let position = window.outer_position()?;
        let size = window.outer_size()?;
        Ok(Rect {
            x: position.x,
            y: position.y,
            width: size.width,
            height: size.height,
        })
    }

    fn right(self) -> i64 {
        i64::from(self.x) + i64::from(self.width)
    }

    fn bottom(self) -> i64 {
        i64::from(self.y) + i64::from(self.height)
    }

    fn contains(self, (x, y): (i32, i32)) -> bool {
        x >= self.x && i64::from(x) < self.right() && y >= self.y && i64::from(y) < self.bottom()
    }
}

/// Is the middle of a `size` window at `pos` on one of these screens?
fn on_a_screen(pos: (i32, i32), size: (u32, u32), areas: &[Rect]) -> bool {
    let middle = (
        pos.0.saturating_add((size.0 / 2) as i32),
        pos.1.saturating_add((size.1 / 2) as i32),
    );
    areas.iter().any(|area| area.contains(middle))
}

/// Top-left corner for a `size` window in the bottom-right of `area`, `margin` from its edges.
fn corner(area: Rect, size: (u32, u32), margin: i32) -> (i32, i32) {
    (
        (area.right() - i64::from(size.0) - i64::from(margin)) as i32,
        (area.bottom() - i64::from(size.1) - i64::from(margin)) as i32,
    )
}

/// Top-left corner for the card: right-aligned with the pill and kept on the screen; above
/// the pill, or below it when there is no room above.
fn peek_origin(pill: Rect, size: (u32, u32), area: Rect) -> (i32, i32) {
    let (width, height) = (i64::from(size.0), i64::from(size.1));
    let x = (pill.right() - width)
        .min(area.right() - width)
        .max(i64::from(area.x));
    let above = i64::from(pill.y) - height;
    let y = if above >= i64::from(area.y) {
        above
    } else {
        pill.bottom()
    };
    (x as i32, y as i32)
}

/// -[NSWindow setCanHide:NO]: Quick Ask hands the keyboard back by hiding the whole app
/// (windows.rs), and the buddy must stay on screen when it does. Tauri has no API for it.
#[cfg(target_os = "macos")]
fn stay_when_app_hides<R: Runtime>(window: &WebviewWindow<R>) {
    use std::ffi::{c_char, c_void};

    #[link(name = "objc")]
    extern "C" {
        fn sel_registerName(name: *const c_char) -> *const c_void;
        fn objc_msgSend();
    }

    let Ok(ns_window) = window.ns_window() else {
        return;
    };
    let ns_window = ns_window as usize;
    let _ = window.run_on_main_thread(move || {
        // SAFETY: `ns_window` is this window's NSWindow, which lives as long as the app (the
        // buddy is hidden, never closed), messaged on the main thread; setCanHide: takes one
        // BOOL and returns nothing.
        unsafe {
            let set_can_hide = std::mem::transmute::<
                unsafe extern "C" fn(),
                unsafe extern "C" fn(*mut c_void, *const c_void, bool),
            >(objc_msgSend);
            set_can_hide(
                ns_window as *mut c_void,
                sel_registerName(c"setCanHide:".as_ptr()),
                false,
            );
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    fn url(s: &str) -> Url {
        s.parse().unwrap()
    }

    fn rect(x: i32, y: i32, width: u32, height: u32) -> Rect {
        Rect {
            x,
            y,
            width,
            height,
        }
    }

    #[test]
    fn the_buddy_loads_its_pages_of_the_stack_frontend() {
        let base = url(windows::CRAWLER_URL);
        assert_eq!(
            base.join(BUDDY_PATH).unwrap().as_str(),
            "http://localhost:3000/buddy"
        );
        assert_eq!(nav(&base.join(BUDDY_PATH).unwrap()), Nav::Stay);
        assert_eq!(nav(&base.join(PEEK_PATH).unwrap()), Nav::Stay);
    }

    #[test]
    fn a_click_on_the_buddy_opens_the_main_window() {
        for u in [
            "http://localhost:3000/",
            "http://localhost:3000/activity",
            "http://localhost:3000/login",
            "http://127.0.0.1:3000/chat",
        ] {
            assert_eq!(nav(&url(u)), Nav::OpenInApp, "{u}");
        }
    }

    #[test]
    fn the_buddy_sends_other_sites_away_and_drops_local_schemes() {
        assert_eq!(nav(&url("https://example.com/buddy")), Nav::OpenInBrowser);
        assert_eq!(nav(&url("http://localhost:8000/buddy")), Nav::OpenInBrowser);
        assert_eq!(nav(&url("file:///etc/passwd")), Nav::Block);
        assert_eq!(nav(&url("javascript:alert(1)")), Nav::Block);
    }

    #[test]
    fn the_buddy_starts_in_the_bottom_right_corner_above_the_dock() {
        // A 1440x875 work area below a 25px menu bar (Dock below it), 2x: 2880x1750 at y=50.
        let area = rect(0, 50, 2880, 1750);
        assert_eq!(
            corner(area, (608, 128), 32),
            (2880 - 608 - 32, 1800 - 128 - 32)
        );
    }

    #[test]
    fn a_saved_spot_counts_only_while_its_screen_is_there() {
        let screens = [rect(0, 0, 1440, 900), rect(1440, 0, 1920, 1080)];
        assert!(on_a_screen((100, 700), (304, 64), &screens));
        assert!(on_a_screen((3000, 900), (304, 64), &screens));
        // The second screen was unplugged.
        assert!(!on_a_screen((3000, 900), (304, 64), &screens[..1]));
        // Mostly off the edge.
        assert!(!on_a_screen((1300, 880), (304, 64), &screens[..1]));
    }

    #[test]
    fn the_card_sits_above_the_pill_or_below_it_at_the_top() {
        let area = rect(0, 25, 1440, 875);
        // Above, right edges lined up.
        assert_eq!(
            peek_origin(rect(1120, 820, 304, 64), (304, 244), area),
            (1120, 820 - 244)
        );
        // No room above: below.
        assert_eq!(
            peek_origin(rect(1120, 40, 304, 64), (304, 244), area),
            (1120, 104)
        );
        // A pill hanging off the left edge: the card stays on the screen.
        assert_eq!(
            peek_origin(rect(-200, 600, 304, 64), (304, 244), area),
            (0, 356)
        );
    }

    #[test]
    fn rect_contains_its_inside_only() {
        let r = rect(10, 20, 30, 40);
        assert!(r.contains((10, 20)));
        assert!(r.contains((39, 59)));
        assert!(!r.contains((40, 20)));
        assert!(!r.contains((10, 60)));
        assert!(!r.contains((9, 30)));
    }

    #[test]
    fn prefs_read_old_or_partial_files() {
        let prefs: Prefs = serde_json::from_str("{}").unwrap();
        assert_eq!(prefs, Prefs::default());
        let prefs: Prefs = serde_json::from_str(r#"{"hidden":true}"#).unwrap();
        assert!(prefs.hidden && prefs.position.is_none());
        let saved = Prefs {
            hidden: false,
            position: Some((-40, 900)),
        };
        let round: Prefs = serde_json::from_slice(&serde_json::to_vec(&saved).unwrap()).unwrap();
        assert_eq!(round, saved);
    }
}
