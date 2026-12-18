//! Restart policy and crash detection for the native backend.
//!
//! Why it exists: `mac/crawler-native.sh` starts the backend detached and exits, so nothing
//! noticed when it died and reminders, schedules, triggers and the Telegram/Slack bots stopped
//! silently. The app (commands.rs) polls `crashed()` and restarts through the normal Start job
//! (same script, same health check, same log), paced by `Backoff`.
//!
//! A crash is "pid file present, process gone". A deliberate stop (`crawler-native.sh stop`,
//! the app's Stop, Quit, an update) removes the pid file, so it never looks like a crash.

use std::path::Path;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

/// Failures in a row (without 60 s of health between them) before the app stops retrying.
pub const MAX_FAILURES: u32 = 5;
/// Healthy this long and the failure count starts over.
pub const HEALTHY_RESET: Duration = Duration::from_secs(60);
/// The backend log lines shown when the app gives up.
pub const GIVE_UP_LOG_LINES: usize = 40;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Decision {
    RestartAfter(Duration),
    GiveUp,
}

#[derive(Debug, Default)]
pub struct Backoff {
    failures: u32,
    healthy_since: Option<Instant>,
}

impl Backoff {
    /// The backend answered at `now`; after `HEALTHY_RESET` of that, forget past failures.
    pub fn healthy(&mut self, now: Instant) {
        let since = *self.healthy_since.get_or_insert(now);
        if now.duration_since(since) >= HEALTHY_RESET {
            self.failures = 0;
        }
    }

    /// The backend died at `now`: 1 s, 2 s, 4 s, 8 s, then give up on the 5th.
    pub fn crashed(&mut self, now: Instant) -> Decision {
        self.healthy(now); // credit a long healthy run first
        self.healthy_since = None;
        self.failures += 1;
        if self.failures >= MAX_FAILURES {
            Decision::GiveUp
        } else {
            Decision::RestartAfter(Duration::from_secs(1 << (self.failures - 1)))
        }
    }

    /// The user's Retry / Start: a clean slate.
    pub fn reset(&mut self) {
        *self = Backoff::default();
    }

    pub fn failures(&self) -> u32 {
        self.failures
    }
}

/// The pid file names a process that is no longer there.
pub fn crashed(pid_file: &Path) -> bool {
    let Ok(text) = std::fs::read_to_string(pid_file) else {
        return false; // no pid file: never started, or stopped on purpose
    };
    let Ok(pid) = text.trim().parse::<u32>() else {
        return false;
    };
    !pid_alive(pid)
}

pub fn pid_alive(pid: u32) -> bool {
    Command::new("/bin/kill")
        .args(["-0", &pid.to_string()])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .is_ok_and(|s| s.success())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn secs(n: u64) -> Duration {
        Duration::from_secs(n)
    }

    #[test]
    fn delays_double_then_give_up_on_the_fifth() {
        let t = Instant::now();
        let mut b = Backoff::default();
        let got: Vec<_> = (0..5).map(|i| b.crashed(t + secs(i))).collect();
        assert_eq!(
            got,
            vec![
                Decision::RestartAfter(secs(1)),
                Decision::RestartAfter(secs(2)),
                Decision::RestartAfter(secs(4)),
                Decision::RestartAfter(secs(8)),
                Decision::GiveUp,
            ]
        );
    }

    #[test]
    fn sixty_healthy_seconds_reset_the_count() {
        let t = Instant::now();
        let mut b = Backoff::default();
        b.crashed(t);
        b.crashed(t);
        b.healthy(t + secs(10));
        b.healthy(t + secs(69));
        assert_eq!(b.failures(), 2, "59 s is not enough");
        b.healthy(t + secs(70));
        assert_eq!(b.failures(), 0);
        assert_eq!(b.crashed(t + secs(71)), Decision::RestartAfter(secs(1)));
    }

    #[test]
    fn a_long_healthy_run_before_the_crash_counts() {
        let t = Instant::now();
        let mut b = Backoff::default();
        for _ in 0..3 {
            b.crashed(t);
        }
        b.healthy(t);
        assert_eq!(b.crashed(t + secs(120)), Decision::RestartAfter(secs(1)));
    }

    #[test]
    fn a_crash_restarts_the_healthy_clock() {
        let t = Instant::now();
        let mut b = Backoff::default();
        b.healthy(t);
        b.crashed(t + secs(5));
        b.healthy(t + secs(30)); // new clock starts here, not at t
        b.healthy(t + secs(80));
        assert_eq!(b.failures(), 1);
    }

    #[test]
    fn retry_resets() {
        let mut b = Backoff::default();
        let t = Instant::now();
        for _ in 0..5 {
            b.crashed(t);
        }
        b.reset();
        assert_eq!(b.crashed(t), Decision::RestartAfter(secs(1)));
    }

    #[test]
    #[cfg(unix)] // pid_alive shells out to /bin/kill; the supervisor only runs for the Mac native stack
    fn only_a_stale_pid_file_is_a_crash() {
        let dir = tempfile::tempdir().unwrap();
        let f = dir.path().join("backend.pid");
        assert!(!crashed(&f), "no pid file = stopped on purpose");
        std::fs::write(&f, format!("{}\n", std::process::id())).unwrap();
        assert!(!crashed(&f), "a live process is not a crash");
        std::fs::write(&f, "999999999\n").unwrap();
        assert!(crashed(&f));
    }
}
