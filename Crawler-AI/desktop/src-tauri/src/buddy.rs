//! The Crawler buddy: Crawler's worm, always on top in a corner of the screen and animated by
//! what Crawler is doing (the web app's /buddy page), and the card with what it is doing, watching
//! and did last (/buddy?peek=1) that shows while the pointer rests on the worm.
//!
//! Why it exists: an owner who texts or emails Crawler a task must be able to see, without
//! opening anything, that Crawler is alive and what it is doing, without the buddy getting in
//! the way. It shows once Crawler AI opens, unless the owner turned it off in the tray ("Show
//! Crawler buddy"). Dragged anywhere, it slides to the nearest corner and keeps to that corner
//! from then on. Neither window takes focus, both are hidden from screen capture, and both stay
//! on screen when Quick Ask hands the keyboard back by hiding the app. A link in the card opens
//! Crawler AI's main window (windows.rs, `Nav::OpenInApp`); the worm's only IPC is being dragged
//! (capabilities/buddy.json).
//!
//! The card is a window of its own because a page cannot see the pointer over a window that
//! never takes focus (WebKit tracks hover in the key window only): a thread here watches the
//! pointer instead. On a Mac the corner is worked out in AppKit's own screen coordinates: tauri's
//! physical pixels mix up screens of different scales (a Retina screen beside a plain one, or one
//! asleep at launch, put the buddy in the middle of the screen).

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
/// Logical sizes: the worm with room to pace, in a transparent window, and the card.
const BUDDY_SIZE: (f64, f64) = (80.0, 56.0);
const PEEK_SIZE: (f64, f64) = (304.0, 320.0);
/// Gap between the buddy's window and the screen's edges (and the Dock), in points.
const MARGIN: f64 = 8.0;
const HOVER_POLL: Duration = Duration::from_millis(150);
/// Polls the pointer must rest on the worm before the card shows (so passing over it does not).
const HOVER_POLLS_TO_SHOW: u8 = 2;
/// Polls between checks that the buddy is still in its corner (the Dock or the screens changed).
const POLLS_TO_KEEP: u32 = 20;

/// The corner of the screen the buddy keeps to.
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Corner {
    TopLeft,
    TopRight,
    BottomLeft,
    #[default]
    BottomRight,
}

impl Corner {
    #[cfg(any(target_os = "macos", test))]
    fn of(top: bool, left: bool) -> Self {
        match (top, left) {
            (true, true) => Corner::TopLeft,
            (true, false) => Corner::TopRight,
            (false, true) => Corner::BottomLeft,
            (false, false) => Corner::BottomRight,
        }
    }

    fn is_top(self) -> bool {
        matches!(self, Corner::TopLeft | Corner::TopRight)
    }

    fn is_left(self) -> bool {
        matches!(self, Corner::TopLeft | Corner::BottomLeft)
    }
}

/// What the owner chose: the buddy on or off, and its corner. (Files from before corners also
/// hold a free `position`, which is ignored: that is how the buddy ended up mid-screen.)
#[derive(Debug, Default, Clone, PartialEq, Eq, Serialize, Deserialize)]
struct Prefs {
    #[serde(default)]
    hidden: bool,
    #[serde(default)]
    corner: Corner,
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
            .map(|buddy| pin(&buddy, Pin::Start))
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
            if window.label() == BUDDY_WINDOW && payload.event() == PageLoadEvent::Finished {
                let prefs = load();
                let _ = window.eval(corner_js(prefs.corner));
                if !prefs.hidden {
                    let _ = window.show();
                }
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

/// Tells the page which corner the buddy is in, so the worm faces into the screen.
fn corner_js(corner: Corner) -> String {
    let name = serde_json::to_string(&corner).unwrap_or_default();
    format!("document.documentElement.dataset.corner = {name};")
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Pin {
    /// Into its corner of the menu bar's screen (opening).
    Start,
    /// Back into its corner of the screen it is on, if it drifted (the Dock or screens changed).
    Keep,
    /// Into the corner nearest where it was dropped, which it keeps from then on.
    Snap,
}

/// Puts the buddy in its corner, in AppKit's points (y grows upward; an origin is a window's
/// bottom-left corner), so it lands right whatever the screens' scales.
#[cfg(target_os = "macos")]
fn pin<R: Runtime>(buddy: &WebviewWindow<R>, how: Pin) {
    use objc2_app_kit::NSScreen;
    use objc2_foundation::NSRect;

    fn frame(rect: NSRect) -> Frame {
        [
            rect.origin.x,
            rect.origin.y,
            rect.size.width,
            rect.size.height,
        ]
    }

    let page = buddy.clone();
    on_ns_window(buddy, move |window, mtm| {
        let screen = match how {
            Pin::Start => None,
            Pin::Keep | Pin::Snap => window.screen(),
        };
        let Some(screen) = screen.or_else(|| NSScreen::screens(mtm).firstObject()) else {
            return;
        };
        let area = frame(screen.visibleFrame());
        let now = window.frame();
        let corner = match how {
            Pin::Snap => {
                let corner = nearest(area, frame(now), true);
                let mut prefs = load();
                prefs.corner = corner;
                save(&prefs);
                let _ = page.eval(corner_js(corner));
                corner
            }
            Pin::Start | Pin::Keep => load().corner,
        };
        let (x, y) = spot(
            area,
            (now.size.width, now.size.height),
            corner,
            MARGIN,
            true,
        );
        if (now.origin.x - x).abs() >= 1.0 || (now.origin.y - y).abs() >= 1.0 {
            let to = NSRect::new(objc2_foundation::NSPoint::new(x, y), now.size);
            window.setFrame_display_animate(to, true, how == Pin::Snap);
        }
    });
}

/// Elsewhere tauri's physical pixels agree across screens: the corner of the main screen at
/// opening, and wherever it is dragged after that.
#[cfg(not(target_os = "macos"))]
fn pin<R: Runtime>(buddy: &WebviewWindow<R>, how: Pin) {
    if how != Pin::Start {
        return;
    }
    let place = || -> tauri::Result<()> {
        let Some(monitor) = buddy.primary_monitor()? else {
            return Ok(());
        };
        let area = Rect::of(*monitor.work_area());
        let size = buddy.outer_size()?;
        let (x, y) = spot(
            [
                f64::from(area.x),
                f64::from(area.y),
                f64::from(area.width),
                f64::from(area.height),
            ],
            (f64::from(size.width), f64::from(size.height)),
            load().corner,
            MARGIN * monitor.scale_factor(),
            false,
        );
        buddy.set_position(PhysicalPosition::new(x as i32, y as i32))
    };
    if let Err(err) = place() {
        eprintln!("crawler-ai: could not put the Crawler buddy in its corner: {err}");
    }
}

/// Is the left mouse button down (the buddy may still be mid-drag)?
#[cfg(target_os = "macos")]
fn mouse_down() -> bool {
    objc2_app_kit::NSEvent::pressedMouseButtons() & 1 != 0
}

#[cfg(not(target_os = "macos"))]
fn mouse_down() -> bool {
    false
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
    /// Polls in a row with the pointer on a still buddy.
    resting: u8,
    /// Where the buddy was at the last poll: a moving buddy (being dragged) shows no card.
    last: Option<(i32, i32)>,
    /// It moved and has not been put in a corner since.
    moved: bool,
    /// Polls since it was last checked to be in its corner.
    polls: u32,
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
        // Dropped (it stopped and the button is up): into the nearest corner. Otherwise, now and
        // then, back into its corner if the Dock or the screens moved it.
        if !still {
            self.moved = true;
        } else if self.moved {
            if !mouse_down() {
                self.moved = false;
                pin(&buddy, Pin::Snap);
            }
        } else {
            self.polls = (self.polls + 1) % POLLS_TO_KEEP;
            if self.polls == 0 {
                pin(&buddy, Pin::Keep);
            }
        }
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
        // The card sits at the end of its window nearest the worm.
        let side = if y < pill.y { "above" } else { "below" };
        peek.eval(format!("document.documentElement.dataset.side = '{side}';"))?;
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

/// A screen's area or a window's frame: x, y, width, height.
type Frame = [f64; 4];

/// Origin of a `size` window in `corner` of `area`, `margin` in from its edges. `y_up`: AppKit's
/// coordinates, where y grows upward (the top of a screen is its largest y).
fn spot(area: Frame, size: (f64, f64), corner: Corner, margin: f64, y_up: bool) -> (f64, f64) {
    let [x, y, width, height] = area;
    let left = if corner.is_left() {
        x + margin
    } else {
        x + width - size.0 - margin
    };
    let low = if corner.is_top() != y_up {
        y + margin
    } else {
        y + height - size.1 - margin
    };
    (left, low)
}

/// The corner of `area` nearest the middle of `frame`.
#[cfg(any(target_os = "macos", test))]
fn nearest(area: Frame, frame: Frame, y_up: bool) -> Corner {
    let left = frame[0] + frame[2] / 2.0 < area[0] + area[2] / 2.0;
    let low = frame[1] + frame[3] / 2.0 < area[1] + area[3] / 2.0;
    Corner::of(low != y_up, left)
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
    on_ns_window(window, |window, _| window.setCanHide(false));
}

/// Runs `f` on the main thread with a buddy window's NSWindow.
#[cfg(target_os = "macos")]
fn on_ns_window<R: Runtime>(
    window: &WebviewWindow<R>,
    f: impl FnOnce(&objc2_app_kit::NSWindow, objc2::MainThreadMarker) + Send + 'static,
) {
    let Ok(ns_window) = window.ns_window() else {
        return;
    };
    let ns_window = ns_window as usize;
    let _ = window.run_on_main_thread(move || {
        let Some(mtm) = objc2::MainThreadMarker::new() else {
            return;
        };
        // SAFETY: a buddy window's NSWindow, which lives as long as the app (the buddy is
        // hidden, never closed), used on the main thread.
        f(
            unsafe { &*(ns_window as *const objc2_app_kit::NSWindow) },
            mtm,
        );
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
    fn the_buddy_sits_in_each_corner_either_way_up() {
        // A 2560x1415 area above a 25pt Dock, buddy 112x72, 8pt in.
        let area = [0.0, 25.0, 2560.0, 1415.0];
        let size = (112.0, 72.0);
        let (right, left) = (2560.0 - 112.0 - 8.0, 8.0);
        // AppKit: y up, the Dock at the bottom.
        let (low, high) = (25.0 + 8.0, 1440.0 - 72.0 - 8.0);
        assert_eq!(
            spot(area, size, Corner::BottomRight, 8.0, true),
            (right, low)
        );
        assert_eq!(spot(area, size, Corner::BottomLeft, 8.0, true), (left, low));
        assert_eq!(spot(area, size, Corner::TopRight, 8.0, true), (right, high));
        assert_eq!(spot(area, size, Corner::TopLeft, 8.0, true), (left, high));
        // y down: the top is the small y.
        assert_eq!(spot(area, size, Corner::TopLeft, 8.0, false), (left, low));
        assert_eq!(
            spot(area, size, Corner::BottomRight, 8.0, false),
            (right, high)
        );
    }

    #[test]
    fn a_dropped_buddy_goes_to_the_nearest_corner() {
        // The second screen of a pair, left of and lower than the first (AppKit, y up).
        let area = [-1152.0, -200.0, 1152.0, 2048.0];
        let at = |x: f64, y: f64| [x, y, 112.0, 72.0];
        assert_eq!(nearest(area, at(-200.0, -150.0), true), Corner::BottomRight);
        assert_eq!(nearest(area, at(-1100.0, -150.0), true), Corner::BottomLeft);
        assert_eq!(nearest(area, at(-200.0, 1700.0), true), Corner::TopRight);
        assert_eq!(nearest(area, at(-1100.0, 1700.0), true), Corner::TopLeft);
        // y down flips top and bottom.
        assert_eq!(nearest(area, at(-200.0, -150.0), false), Corner::TopRight);
        // Dropped, a buddy goes to the corner that `spot` then puts it in.
        for corner in [
            Corner::TopLeft,
            Corner::TopRight,
            Corner::BottomLeft,
            Corner::BottomRight,
        ] {
            let (x, y) = spot(area, (112.0, 72.0), corner, 8.0, true);
            assert_eq!(nearest(area, at(x, y), true), corner);
        }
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
        assert_eq!(prefs.corner, Corner::BottomRight);
        // From before corners: the free position (here the mid-screen one) is dropped.
        let prefs: Prefs =
            serde_json::from_str(r#"{"hidden":true,"position":[832,1968]}"#).unwrap();
        assert!(prefs.hidden && prefs.corner == Corner::BottomRight);
        let saved = Prefs {
            hidden: false,
            corner: Corner::TopLeft,
        };
        let json = serde_json::to_string(&saved).unwrap();
        assert_eq!(json, r#"{"hidden":false,"corner":"top_left"}"#);
        assert_eq!(serde_json::from_str::<Prefs>(&json).unwrap(), saved);
        assert_eq!(
            corner_js(Corner::TopLeft),
            r#"document.documentElement.dataset.corner = "top_left";"#
        );
    }
}
