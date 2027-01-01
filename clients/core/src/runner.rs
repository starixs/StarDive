//! The command line both client binaries share.
//!
//! ```text
//! stardive-windows [--fake] [--brain ws://127.0.0.1:8765/v1/session]
//!                  [--text "..." | --stay SECONDS]
//!                  [--mode drive|background] [--seconds N]
//! ```
//!
//! Drive (foreground) is the default. `--fake` uses the fake backends (fixture
//! frame, scripted accessibility tree, input recorder): nothing on this machine
//! is captured or touched. Without `--fake` the OS backends are used once they
//! exist. A headless client denies every confirmation.

use std::io::{self, Write};
use std::sync::mpsc::{SyncSender, TrySendError, sync_channel};
use std::time::{Duration, Instant};

use crate::backend::{Backends, SampleResult};
use crate::consent;
use crate::disclosure;
use crate::fakes;
use crate::owner;
use crate::pacing::{Decision as PaceDecision, FramePacer, LOCAL_SAMPLE_INTERVAL};
use crate::privacy::CaptureScope;
use crate::protocol::{BrainEvent, DEFAULT_BRAIN_URL, Mode};
use crate::session::{ANOTHER_FREEFALL, Client, ClientConfig, UserMonitor};
use crate::transport::{Transport, WsTransport};

#[derive(Debug, Clone, PartialEq)]
pub struct Args {
    pub brain: String,
    pub text: Option<String>,
    pub mode: Mode,
    pub fake: bool,
    pub seconds: u64,
    /// Accept the recipients the run names without being asked (real runs
    /// ask in the terminal before the first frame).
    pub yes: bool,
    /// Seconds to hold the session open with no task of its own, so an MCP
    /// `freefall_observe`/`freefall_act` driver (or the app) can use this
    /// client's captures and input. 0 is the same as omitting --stay.
    pub stay: u64,
}

impl Args {
    /// A run with no task and no stay only checks the connection: the fake
    /// backends stand in, so no screen backend (on Wayland the share dialog)
    /// is opened and no frame is sent. --stay is not one: it holds the
    /// session for a driver that reads this client's real captures.
    pub fn connection_check(&self) -> bool {
        self.text.is_none() && self.stay == 0
    }
}

pub fn parse_args(args: &[String]) -> Result<Args, String> {
    parse_options(args)?.ok_or_else(|| USAGE.into())
}

/// Only a flag in option position requests help. Values such as `--text -h` stay literal.
fn parse_options(args: &[String]) -> Result<Option<Args>, String> {
    parse_options_for(args, true)
}

fn parse_options_for(args: &[String], supports_background: bool) -> Result<Option<Args>, String> {
    let usage = if supports_background { USAGE } else { LINUX_USAGE };
    let mut help = false;
    let mut a = Args {
        fake: false,
        brain: DEFAULT_BRAIN_URL.into(),
        text: None,
        mode: Mode::Drive,
        seconds: 30,
        yes: false,
        stay: 0,
    };
    let mut it = args.iter();
    while let Some(flag) = it.next() {
        let mut value = || it.next().cloned().ok_or(format!("{flag} needs a value"));
        match flag.as_str() {
            "--brain" => a.brain = value()?,
            arg if matches!(arg.split('=').next(), Some("--provider" | "--model")) => {
                return Err(format!(
                    "Sign in with a Raixis account and select a model on the brain with --provider raixis:MODEL.\n\
                     Use --brain URL to connect this client to a running brain.\n{usage}"
                ));
            }
            "--text" => a.text = Some(value()?),
            "--mode" => {
                let raw = value()?;
                let mode = Mode::parse(&raw).ok_or(if supports_background {
                    "mode is drive or background"
                } else {
                    "mode is drive"
                })?;
                if !supports_background && mode == Mode::Background {
                    return Err(LINUX_BACKGROUND_UNSUPPORTED.into());
                }
                a.mode = mode;
            }
            "--seconds" => a.seconds = value()?.parse().map_err(|_| "seconds must be a number")?,
            "--stay" => a.stay = value()?.parse().map_err(|_| "stay must be a number of seconds")?,
            "--fake" => a.fake = true,
            "--yes" => a.yes = true,
            "--help" | "-h" => help = true,
            other => return Err(format!("unknown argument {other}\n{usage}")),
        }
    }
    if a.text.as_ref().is_some_and(|text| text.trim().is_empty()) {
        return Err("--text needs a non-empty request".into());
    }
    if a.stay > 0 && a.text.is_some() {
        // The session would be busy with the client's own task, which is the
        // exact case an outside driver cannot use.
        return Err("--stay holds the session open for another driver; drop --text".into());
    }
    Ok((!help).then_some(a))
}

pub const USAGE: &str =
    "usage: [--fake] [--brain URL] [--text TEXT | --stay SECONDS] [--mode drive|background] [--seconds N] [--yes]";
pub const LINUX_USAGE: &str =
    "usage: [--fake] [--brain URL] [--text TEXT | --stay SECONDS] [--mode drive] [--seconds N] [--yes]";
pub const LINUX_BACKGROUND_UNSUPPORTED: &str =
    "background mode is not supported on Linux in single-screen mode; use --mode drive";

/// Print a local help page without starting a service, opening a capture
/// portal or requesting input permissions. Keep machine-readable runs quiet.
pub fn local_help(args: &[String], name: &str, platform: &str, extra: Option<&str>) -> bool {
    let [arg] = args else { return false };
    print_local(arg, name, platform, extra)
}

/// A help request prints the same local page, after all options have passed validation.
pub fn parse_cli(args: &[String], name: &str, platform: &str, extra: Option<&str>) -> Result<Option<Args>, String> {
    let command = parse_options_for(args, platform != "Linux")?;
    if command.is_none() {
        print_local("--help", name, platform, extra);
    }
    Ok(command)
}

fn format_local_help(name: &str, platform: &str, extra: Option<&str>) -> String {
    let version = env!("CARGO_PKG_VERSION");
    let supports_background = platform != "Linux";
    let mut out = format!(
        "StarDive {version}   /   {platform} preview\n\n\
usage: {name} [--text TEXT | --stay SECONDS] [--brain URL]\n"
    );
    if supports_background {
        out.push_str("       [--mode drive|background]\n");
    } else {
        out.push_str("       [--mode drive]\n");
    }
    out.push_str("       [--fake] [--seconds N] [--yes]\n");
    if let Some(line) = extra {
        out.push_str(line);
        out.push('\n');
    }
    out.push_str(
        "\n  drive        Operate the desktop with real input (default). Move the mouse or press Esc twice to stop.\n",
    );
    if supports_background {
        out.push_str("  background   Send input to windows on the selected screen. Press Esc twice to stop.\n");
    }
    out.push_str("\n--text runs one task. A positive --stay keeps the session open for MCP.\n");
    out.push_str("Both share the selected screen only.\n");
    out.push_str("--fake uses a synthetic desktop. --yes accepts the data recipients.\n");
    out.push_str("For a connection check, omit --text and --stay (--stay 0 is the default).\n");
    out.push_str(&format!(
        "\nTry  {name} --fake --mode drive --text \"find the search field\""
    ));
    out
}

fn print_local(arg: &str, name: &str, platform: &str, extra: Option<&str>) -> bool {
    let version = env!("CARGO_PKG_VERSION");
    match arg {
        "--version" => println!("StarDive {version} ({platform})"),
        "-h" | "--help" => println!("{}", format_local_help(name, platform, extra)),
        _ => return false,
    }
    true
}

/// Brain errors that refuse the request itself (e.g. missing API key).
const REFUSED_REQUEST: [&str; 1] = ["missing_key"];
/// What a connection check prints when there is no task or positive stay.
pub const NO_SCREEN_SENT: &str = "connected, no screen sent (no --text: connection check only)";
/// Printed for a brain this launch did not start: it holds no token we
/// gave it, so it cannot prove what it is.
pub const NOT_VERIFIED: &str = "brain not verified: this launch did not start the brain";

/// The binaries' exit code for a run: 0 when the task finished (or there was
/// no task, only a connection check), 3 when another StarDive's brain refused
/// the run, 1 with the reason on stderr otherwise.
/// Lines already went to stdout, so a failed task still shows its results.
pub fn exit_code(result: Result<(), String>) -> i32 {
    match result {
        Ok(()) => 0,
        Err(e) => {
            eprintln!("error: {e}");
            if e.starts_with(ANOTHER_FREEFALL) {
                ANOTHER_FREEFALL_EXIT
            } else {
                1
            }
        }
    }
}

/// The exit code when another StarDive's brain refused this run: the Start
/// menu entry tells the user to close that StarDive instead of starting a
/// second brain that cannot get the port.
pub const ANOTHER_FREEFALL_EXIT: i32 = 3;

/// Read the CLI arguments without panicking on text the protocol cannot represent.
pub fn args_from_env() -> Result<Vec<String>, &'static str> {
    std::env::args_os()
        .skip(1)
        .map(|arg| {
            arg.into_string()
                .map_err(|_| "error: command-line arguments must be valid Unicode")
        })
        .collect()
}

pub fn main(client_name: &str, real: fn() -> Result<Backends, String>) -> i32 {
    let args = match args_from_env() {
        Ok(args) => args,
        Err(e) => {
            eprintln!("{e}");
            return 2;
        }
    };
    let a = match parse_args(&args) {
        Ok(a) => a,
        Err(e) => {
            eprintln!("{e}");
            return 2;
        }
    };
    let backends = if a.fake {
        fakes::backends().0
    } else {
        match real() {
            Ok(b) => b,
            Err(e) => {
                eprintln!("{e}");
                return 2;
            }
        }
    };
    let mut hooks = RunHooks::fake();
    if !a.fake {
        hooks.consent = Some(consent::Gate::terminal(a.yes));
    }
    exit_code(with_stdout(|out| out.run(client_name, &a, backends, hooks)))
}

/// What an OS binary adds to [`run`]: the user-input monitor (low-level hooks
/// on Windows), consent gate, and owner token.
pub struct RunHooks {
    /// User input from the OS monitor. The session owns it and polls it
    /// between brain messages and before every command (Esc twice stops
    /// everything, other input takes over).
    pub user_events: UserMonitor,
    /// The consent step before the first frame. None only for `--fake`
    /// runs, which send the fixture frame, never this computer's screen.
    pub consent: Option<consent::Gate>,
    /// The owner token of the brain this run started itself (Windows starts
    /// the bundled brain). None: the token a launcher put in the environment
    /// for this brain URL, if any (`owner::from_env`).
    pub owner_token: Option<String>,
}

impl RunHooks {
    /// The hooks of a `--fake` run: no user input, no consent step.
    pub fn fake() -> Self {
        RunHooks {
            user_events: Box::new(Vec::new),
            consent: None,
            owner_token: None,
        }
    }
}

fn parse_live_max_duration(raw: Option<&str>) -> Option<Duration> {
    let secs = raw?.trim().parse::<u64>().ok()?;
    (secs > 0).then(|| Duration::from_secs(secs))
}

/// Optional total limit for CLI and resident sessions. Idle pause is a separate UI setting.
pub fn live_max_duration() -> Option<Duration> {
    let raw = std::env::var("STARDIVE_LIVE_MAX_SECONDS").ok();
    parse_live_max_duration(raw.as_deref())
}

/// Connect, send one request, answer the brain until the task ends or time is up.
/// A timeout or a task the brain stopped is an error; its lines are dropped
/// (the binaries print the lines even when the request subsequently fails).
pub fn run(client_name: &str, a: &Args, backends: Backends) -> Result<Vec<String>, String> {
    run_with(client_name, a, backends, RunHooks::fake())
}

/// [`run`] with a real target and a user-input monitor.
pub fn run_with(client_name: &str, a: &Args, backends: Backends, hooks: RunHooks) -> Result<Vec<String>, String> {
    let mut lines = Vec::new();
    run_with_output(client_name, a, backends, hooks, |line| lines.push(line))?;
    Ok(lines)
}

/// [`run_with`] that hands each line to `output` as it comes, so command
/// results and replies stay visible even when the task fails.
pub fn run_with_output(
    client_name: &str,
    a: &Args,
    backends: Backends,
    hooks: RunHooks,
    mut output: impl FnMut(String),
) -> Result<(), String> {
    // Keep collecting and callback APIs on the caller thread, results first.
    run_session(
        client_name,
        a,
        backends,
        hooks,
        |line| {
            output(line);
            Ok(())
        },
        None,
    )
}

/// One run on stdout. Taking the handle by value keeps its writer scoped to one session.
pub struct Terminal<'a>(&'a mut Report);

#[derive(Default)]
struct Report {
    writer: Option<std::thread::JoinHandle<io::Result<()>>>,
    grouped: bool,
    trailing: Vec<String>,
}

fn stdout_line(line: String) -> io::Result<()> {
    let mut out = io::stdout().lock();
    writeln!(out, "{line}")?;
    out.flush()
}

fn output_error(err: io::Error) -> String {
    format!("stdout: {err}")
}

/// Finish output outside the session, OS monitors, and any locally started service.
/// A slow reader can delay process exit, but cannot keep an input hook or key held.
pub fn with_stdout(run: impl FnOnce(Terminal<'_>) -> Result<(), String>) -> Result<(), String> {
    let mut out = Report::default();
    let outcome = run(Terminal(&mut out));
    match (outcome, out.finish(stdout_line)) {
        // Keep the task error first: the exit code also distinguishes an owner mismatch.
        (Err(task), Err(output)) => Err(format!("{task}\n{output}")),
        (task, output) => task.and(output),
    }
}

impl Terminal<'_> {
    /// The desktop launcher consumes the original results-first report.
    pub fn grouped(self) -> Self {
        self.0.grouped = true;
        self
    }

    pub fn run(self, name: &str, a: &Args, backends: Backends, hooks: RunHooks) -> Result<(), String> {
        run_session(name, a, backends, hooks, stdout_line, Some(self.0))
    }
}

impl Report {
    fn start(
        &mut self,
        mut write: impl FnMut(String) -> io::Result<()> + Send + 'static,
    ) -> Option<SyncSender<String>> {
        if self.grouped {
            return None;
        }
        let (tx, rx) = sync_channel(REPLY_BURST);
        let worker = std::thread::Builder::new()
            .spawn(move || {
                for text in rx {
                    write(format!("say: {text}"))?;
                }
                Ok(())
            })
            .ok()?; // If the thread cannot start, keep the normal report.
        self.writer = Some(worker);
        Some(tx)
    }

    fn finish(self, mut write: impl FnMut(String) -> io::Result<()>) -> Result<(), String> {
        if let Some(worker) = self.writer {
            worker
                .join()
                .map_err(|_| "reply writer panicked")?
                .map_err(output_error)?;
        }
        for line in self.trailing {
            write(line).map_err(output_error)?;
        }
        Ok(())
    }
}

fn run_session(
    client_name: &str,
    a: &Args,
    backends: Backends,
    mut hooks: RunHooks,
    mut output: impl FnMut(String) -> io::Result<()>,
    mut terminal: Option<&mut Report>,
) -> Result<(), String> {
    // Don't submit a task the client would abandon at once.
    if a.text.is_some() && a.seconds == 0 {
        return Err("no task submitted: --seconds must be positive with --text".into());
    }
    let mut cfg = ClientConfig::new(client_name);
    cfg.confirm_risky = std::env::var("STARDIVE_CONFIRM_RISKY").as_deref() != Ok("0");
    // A brain this launch started proves its token before anything is sent
    // (Session::start fails otherwise); any other brain is named unverified.
    cfg.owner_token = hooks.owner_token.clone().or_else(|| owner::from_env(&a.brain));
    let verified = cfg.owner_token.is_some();
    cfg.mode = a.mode;
    if a.mode == Mode::Background && !a.connection_check() {
        if a.fake {
            return Err("background mode is not supported with --fake; use --mode drive".into());
        }
        if cfg.platform.as_deref() != Some("windows") {
            return Err("background mode is only supported on Windows".into());
        }
        if !verified {
            return Err(
                "background mode requires an owner-verified brain (let stardive-windows launch the bundled brain, or set both FREEFALL_OWNER_TOKEN and FREEFALL_OWNER_BRAIN)"
                    .into(),
            );
        }
    }
    if let Some(display) = backends.capture.selected_display() {
        cfg.scope = CaptureScope::FullScreen { display };
    }
    let t = WsTransport::connect(&a.brain, Duration::from_secs(5))?;
    let mut c = Client::new(cfg, t, backends);
    if verified && cfg!(windows) && a.mode == Mode::Drive {
        use crate::safety::PointerTolerance;
        c.set_pointer_tolerance(match std::env::var("STARDIVE_POINTER_TOLERANCE").as_deref() {
            Ok("sensitive") => PointerTolerance::Sensitive,
            Ok("assistive") => PointerTolerance::Assistive,
            _ => PointerTolerance::Standard,
        });
    }
    c.set_user_monitor(hooks.user_events);
    let created = c.start(Duration::from_secs(5))?;
    output(format!("session {} with {}", created.session, created.brain)).map_err(output_error)?;
    if verified {
        output("brain verified: it is the brain this launch started".into()).map_err(output_error)?;
    } else {
        output(format!("{NOT_VERIFIED} at {}", a.brain)).map_err(output_error)?;
    }
    output(disclosure::line(&created, &disclosure::env_base_url)).map_err(output_error)?;
    // No request, no frame: a bare launch (the Linux menu entry, the Windows
    // Start menu check) only checks the connection and sends no frame. The
    // binaries give such a run the fake backends, so no screen backend (on
    // Wayland, the screen-share dialog) is even opened. --stay still sends
    // frames: it holds the session for a driver that reads them.
    if a.connection_check() {
        output(NO_SCREEN_SENT.into()).map_err(output_error)?;
        return Ok(());
    }
    let mut notice = Ok(());
    let ready = ready_to_share(&mut c, hooks.consent.as_mut(), &created, &a.brain, &mut |line| {
        if notice.is_ok() {
            notice = output(line);
        }
    })?;
    notice.map_err(output_error)?;
    let sent = ready
        && c.capture_once().map_err(|e| {
            if a.text.is_some() {
                format!("{e} (initial capture, task text not sent)")
            } else {
                format!("{e} (initial --stay capture)")
            }
        })?;
    if !ready || c.sharing_stopped()? {
        output("stopped: Esc pressed twice".into()).map_err(output_error)?;
        return Ok(());
    }
    for line in log_lines("capture", c.log.drain(..)) {
        output(line).map_err(output_error)?;
    }
    if !sent {
        // A refused first capture (Private-mode plan or guard) used to leave
        // no trace: the run exited 0 with nothing on screen (#793).
        output("first capture sent no frame".into()).map_err(output_error)?;
    }
    let outcome = match &a.text {
        None => {
            output(format!(
                "staying connected for {} s (MCP can drive this session)",
                a.stay
            ))
            .map_err(output_error)?;
            let start = Instant::now();
            stay_connected(&mut c, Duration::from_secs(a.stay), || start.elapsed())
        }
        Some(text) => {
            c.send_text_with_live_provider(text, None)?;
            let start = Instant::now();
            let budget = Duration::from_secs(a.seconds);
            let replies = terminal.as_deref_mut().and_then(|out| out.start(stdout_line));
            wait_for_task_with_live(&mut c, text, false, budget, || start.elapsed(), replies)
        }
    };
    // Exit: let go of anything the agent still holds (the Drop does it too,
    // for error paths; this one reports what was released).
    let released = c.release_input();
    let mut written = Ok(());
    let mut output = |line| {
        if let Some(out) = terminal.as_deref_mut() {
            out.trailing.push(line);
        } else if written.is_ok() {
            written = output(line);
        }
    };
    for r in &c.results {
        output(format!(
            "{} ok={} {}",
            r.cmd_id,
            r.ok,
            r.error.as_deref().unwrap_or_default()
        ));
    }
    for s in &c.said {
        output(format!("say: {s}"));
    }
    if c.stopped() {
        output("stopped: Esc pressed twice".into());
    }
    if !released.is_empty() {
        output(format!("released: {}", released.join(", ")));
    }
    // Windows Background input refusals, one hint per command (public #900).
    for hint in c.refusal_hints() {
        output(hint);
    }
    // The rest of the session log: capture refusals, brain errors,
    // confirmations and release failures (public #907, #806).
    for line in log_lines("log", c.log.drain(..)) {
        output(line);
    }
    outcome.and(written.map_err(output_error))
}

/// A stop can arrive while the terminal is asking, or before a remembered
/// answer is used. Drain it once, before the first frame, task or Live turn.
fn ready_to_share<T: Transport + Send>(
    c: &mut Client<T>,
    gate: Option<&mut consent::Gate>,
    created: &crate::protocol::SessionCreated,
    url: &str,
    output: &mut dyn FnMut(String),
) -> Result<bool, String> {
    if let Some(gate) = gate {
        let mut recipients = disclosure::recipients(created, &disclosure::env_base_url);
        recipients.extend(disclosure::brain_recipient(url));
        c.during_consent(|prompt| gate.check_with_prompt(&recipients, output, prompt))?;
    }
    c.poll_user()?;
    Ok(!c.stopped())
}

/// Session log lines for the terminal, each with `prefix`. A run whose
/// target stays hidden logs the same refusal on every capture, so repeats
/// in a row print once with a count.
pub fn log_lines(prefix: &str, log: impl IntoIterator<Item = String>) -> Vec<String> {
    let mut runs: Vec<(String, usize)> = Vec::new();
    for line in log {
        match runs.last_mut() {
            Some((last, n)) if *last == line => *n += 1,
            _ => runs.push((line, 1)),
        }
    }
    runs.into_iter()
        .map(|(line, n)| match n {
            1 => format!("{prefix}: {line}"),
            n => format!("{prefix}: {line} (x{n})"),
        })
        .collect()
}

/// Bounded settle window after a real action when WGC delivers zero new
/// frames (e.g. a click that produced no visual change), so verification never
/// stalls waiting for the 1 s heartbeat.
const ACTION_IDLE_CONFIRM: Duration = Duration::from_millis(80);

/// True when a brain event signals a user/voice turn boundary whose pending
/// cooled-down frame change should flush immediately.
fn is_user_turn_boundary(event: Option<&BrainEvent>) -> bool {
    matches!(event, Some(BrainEvent::Label(l)) if matches!(l.label.as_str(), "Listening" | "Thinking"))
}

fn is_verification_end_event(event: Option<&BrainEvent>) -> bool {
    matches!(
        event,
        Some(BrainEvent::Label(l)) if matches!(l.label.as_str(), "Idle" | "Paused")
    ) || matches!(
        event,
        Some(BrainEvent::TaskUpdated(t))
            if matches!(t.state.as_str(), "done" | "stopped" | "failed" | "cancelled")
    ) || matches!(event, Some(BrainEvent::Error(_)))
        || matches!(
            event,
            Some(BrainEvent::LiveTranscript(t))
                if t.role == crate::protocol::brain::Speaker::Agent && t.is_final == Some(true)
        )
}

// Let the window paint after posted input, then check again for delayed UI.
// Coalesce rapid commands and leave the ordinary one-second heartbeat intact.
#[derive(Default)]
struct PaintChecks {
    next: Option<Duration>,
    follow_up: bool,
}

impl PaintChecks {
    fn posted(&mut self, now: Duration) {
        let soon = now + Duration::from_millis(80);
        self.next = Some(self.next.map_or(soon, |pending| pending.min(soon)));
        self.follow_up = true;
    }

    fn due(&mut self, now: Duration) -> bool {
        if self.next.is_none_or(|at| now < at) {
            return false;
        }
        self.next = self.follow_up.then_some(now + Duration::from_millis(280));
        self.follow_up = false;
        true
    }
}

/// Track the submitted task by id after its first matching active update.
/// The planner can mark that task or another one done before its reply arrives.
/// Busy runs finish at idle. Peers without busy labels can finish on the update.
struct RunEnd<'a> {
    /// The submitted text: the request's task is the first active one with this title.
    text: &'a str,
    /// True when the text turn was routed through Qwen Live (which finishes by
    /// returning to an idle label without emitting a `task.updated` event).
    live_text: bool,
    /// That task's id, once seen.
    ours: Option<serde_json::Value>,
    /// Its latest state; before it is known, the latest done or stopped of a
    /// task with the request's title.
    state: Option<String>,
    /// A busy label came after the last idle one.
    busy: bool,
}

impl<'a> RunEnd<'a> {
    #[cfg(test)]
    fn new(text: &'a str) -> Self {
        Self::for_live_text(text, false)
    }

    fn for_live_text(text: &'a str, live_text: bool) -> Self {
        RunEnd {
            text,
            live_text,
            ours: None,
            state: None,
            busy: false,
        }
    }

    /// The run's result when `event` ends it.
    fn see(&mut self, event: &BrainEvent) -> Option<Result<(), String>> {
        match event {
            BrainEvent::Label(l) if l.label == "Paused" => {
                let was_busy = std::mem::take(&mut self.busy);
                if self.live_text && self.state.is_none() {
                    return Some(Err("task stopped".into()));
                }
                if was_busy {
                    return self.outcome();
                }
            }
            BrainEvent::Label(l) if l.label == "Listening" => {
                // Older peers can say idle before stopped:
                // then the task's own update ends the run.
                if std::mem::take(&mut self.busy) {
                    if self.live_text && self.state.is_none() {
                        return Some(Ok(()));
                    }
                    return self.outcome();
                }
            }
            BrainEvent::Label(_) => self.busy = true,
            BrainEvent::TaskUpdated(t) => {
                // An MCP task can arrive first with the exact same title.
                // Older peers omit origin, so keep their title fallback.
                if self.ours.is_none() && t.origin.as_deref() == Some("model") {
                    return None;
                }
                if self.ours.is_none() && t.state == "active" && t.title == self.text {
                    self.ours = Some(t.task_id.clone());
                }
                // Another job on this session (an MCP run the brain started
                // in its place) is never this request's result.
                let mine = match &self.ours {
                    Some(id) => *id == t.task_id,
                    None => t.title == self.text,
                };
                if mine && (self.ours.is_some() || matches!(t.state.as_str(), "done" | "stopped")) {
                    self.state = Some(t.state.clone());
                }
                if mine && !self.busy {
                    return self.outcome();
                }
            }
            // Thinking can belong to an overlapping MCP decide. Only our own
            // task update tells us that the brain accepted this request.
            BrainEvent::Error(e)
                if self.state.is_none()
                    && (REFUSED_REQUEST.contains(&e.code.as_str()) || (self.live_text && e.code == "task")) =>
            {
                return Some(Err(e.message.clone()));
            }
            _ => {}
        }
        None
    }

    fn outcome(&self) -> Option<Result<(), String>> {
        match self.state.as_deref() {
            Some("done") => Some(Ok(())),
            Some("stopped") => Some(Err("task stopped".into())),
            _ => None,
        }
    }
}

/// Change-gated capture cap (4 FPS, aligned with macOS `CaptureOptions.maxFPS`).
const CHANGE_FRAME_INTERVAL: Duration = Duration::from_millis(250);
/// Idle heartbeat when the screen has not changed (aligned with macOS `heartbeat`).
const HEARTBEAT_FRAME_INTERVAL: Duration = Duration::from_secs(1);
/// Periodic `client.state` sync cadence even while frames are static/throttled
/// (1:1 with macOS `ClientSession.stateTimer` 0.5 s).
pub const STATE_SYNC_INTERVAL: Duration = Duration::from_millis(500);

/// Answer the brain until the request `text` ends ([`RunEnd`]). `Ok` when its
/// task is done or the user pressed Esc twice (their own stop, reported as a
/// line); an error when the brain stopped or refused it or `budget` ran out.
/// Polls take the remaining budget, so a huge `--seconds` never overflows an
/// `Instant`.
#[cfg(test)]
fn wait_for_task<T: Transport>(
    c: &mut Client<T>,
    text: &str,
    budget: Duration,
    elapsed: impl FnMut() -> Duration,
) -> Result<(), String> {
    wait_for_task_with_live(c, text, false, budget, elapsed, None)
}

// A few replies can arrive in one socket read. Keep both the additional
// storage and the work between user-stop checks independent of task length.
const REPLY_BURST: usize = 8;

fn offer_replies(pending: &mut Vec<String>, tx: &SyncSender<String>) {
    let mut sent = 0;
    for line in pending.iter_mut().take(REPLY_BURST) {
        if let Err(TrySendError::Full(text) | TrySendError::Disconnected(text)) = tx.try_send(std::mem::take(line)) {
            *line = text;
            break;
        }
        sent += 1;
    }
    if sent != 0 {
        pending.drain(..sent);
    }
}

fn wait_for_task_with_live<T: Transport>(
    c: &mut Client<T>,
    text: &str,
    live_text: bool,
    budget: Duration,
    mut elapsed: impl FnMut() -> Duration,
    replies: Option<SyncSender<String>>,
) -> Result<(), String> {
    let mut end = RunEnd::for_live_text(text, live_text);
    let mut last_frame = Duration::ZERO;
    let mut paint = PaintChecks::default();
    let observe_input = c.cfg.owner_token.is_some() && c.cfg.client_name.starts_with("stardive-windows/");
    let mut pacer = FramePacer::default();
    let loop_origin = Instant::now();
    pacer.note_sent(loop_origin, c.last_frame_captured_at());
    let mut pacing_supported: Option<bool> = None;
    let mut action_armed_at: Option<Instant> = None;
    let mut last_sample = loop_origin;
    let mut last_state_sync = loop_origin;
    loop {
        let remaining = budget.saturating_sub(elapsed());
        if remaining.is_zero() {
            break;
        }
        c.poll_user()?;
        if c.stopped() {
            return Ok(());
        }
        let before = c.results_total();
        let wall_now = Instant::now();
        let mut timeout = if c.has_pending_inspect() {
            Duration::ZERO
        } else if pacing_supported == Some(true) {
            let mut t = remaining.min(LOCAL_SAMPLE_INTERVAL);
            if let Some(due) = pacer.next_due_in(wall_now) {
                t = t.min(due);
            }
            t
        } else {
            remaining.min(Duration::from_millis(100))
        };
        if !c.has_pending_inspect()
            && pacing_supported != Some(true)
            && let Some(next) = paint.next
        {
            // Even when due, pump once so a queued reply or stop takes priority.
            timeout = timeout.min(next.min(budget).saturating_sub(elapsed()));
        }
        let event = c.pump(timeout)?;
        if c.stopped() {
            return Ok(()); // Esc twice while a batch ran
        }
        // Retry the oldest unsent line on the next pump, even on an idle poll.
        // Anything still pending at exit stays in the client's bounded history.
        if let Some(tx) = &replies
            && !c.said.is_empty()
        {
            offer_replies(&mut c.said, tx);
        }
        if let Some(outcome) = event.as_ref().and_then(|e| end.see(e)) {
            if live_text && c.interrupted() && outcome.is_ok() {
                return Err("task stopped".into());
            }
            return outcome;
        }
        // A read can cross both the refresh interval and the task timeout.
        let now = elapsed();
        if now >= budget {
            break;
        }
        let wall_now = Instant::now();
        if wall_now.saturating_duration_since(last_state_sync) >= STATE_SYNC_INTERVAL {
            last_state_sync = wall_now;
            let _ = c.sync_state();
        }
        let mut flush_now = false;
        if let Some(posted) = c.take_action_posted_at() {
            action_armed_at = Some(posted);
            if pacing_supported == Some(true) && pacer.note_boundary_with_verification(Some(posted), true, true) {
                flush_now = true;
            }
        }
        let added_results = c.results_total().saturating_sub(before).min(c.results.len());
        let recent_start = c.results.len() - added_results;
        if observe_input
            && c.results[recent_start..].iter().any(|result| {
                (result.ok && result.observed["via"].as_str().is_some_and(|via| via != "noop"))
                    || (!result.ok
                        && result
                            .error
                            .as_deref()
                            .is_some_and(|e| matches!(e, "stale_target" | "stale_context")))
            })
        {
            paint.posted(now);
            if action_armed_at.is_none() {
                action_armed_at = Some(wall_now);
                if pacing_supported == Some(true) && pacer.note_boundary(Some(wall_now), true) {
                    flush_now = true;
                }
            }
        }
        if pacing_supported == Some(true) && is_user_turn_boundary(event.as_ref()) && pacer.note_boundary(None, false) {
            flush_now = true;
        }
        if is_verification_end_event(event.as_ref()) {
            pacer.end_verification();
        }

        if let Some(max_edge) = c.take_pending_inspect() {
            pacer.note_attempt(wall_now);
            let sent = c
                .capture_inspect(max_edge)
                .map_err(|e| format!("{e} (capture refresh, task text already sent)"))?;
            if c.stopped() {
                return Ok(());
            }
            if sent {
                if !c.last_inspect_was_roi() {
                    let done = Instant::now();
                    pacer.note_sent(done, c.last_frame_captured_at());
                    if !pacer.has_action_boundary() {
                        action_armed_at = None;
                    }
                    last_frame = elapsed();
                    last_sample = done;
                }
                continue;
            }
        }

        if pacing_supported != Some(false)
            && (flush_now
                || pacing_supported.is_none()
                || wall_now.saturating_duration_since(last_sample) >= LOCAL_SAMPLE_INTERVAL
                || pacer.next_due_in(wall_now).is_some_and(|d| d.is_zero())
                || action_armed_at.is_some())
        {
            last_sample = wall_now;
            if flush_now {
                pacer.note_attempt(wall_now);
                let sent = c
                    .capture_once()
                    .map_err(|e| format!("{e} (capture refresh, task text already sent)"))?;
                if c.stopped() {
                    return Ok(());
                }
                if sent {
                    let done = Instant::now();
                    pacer.note_sent(done, c.last_frame_captured_at());
                    if !pacer.has_action_boundary() {
                        action_armed_at = None;
                    }
                    last_frame = elapsed();
                }
                continue;
            }
            match c
                .sample_for_pacing()
                .map_err(|e| format!("{e} (capture refresh, task text already sent)"))?
            {
                SampleResult::Unsupported => {
                    pacing_supported = Some(false);
                }
                SampleResult::Sampled {
                    changed, captured_at, ..
                } => {
                    pacing_supported = Some(true);
                    if pacer.on_sample(changed, wall_now, captured_at, false) == PaceDecision::SendNow {
                        pacer.note_attempt(wall_now);
                        let sent = c
                            .capture_once()
                            .map_err(|e| format!("{e} (capture refresh, task text already sent)"))?;
                        if c.stopped() {
                            return Ok(());
                        }
                        if sent {
                            let done = Instant::now();
                            pacer.note_sent_changed(done, c.last_frame_captured_at(), changed.then_some(done));
                            if !pacer.has_action_boundary() {
                                action_armed_at = None;
                            }
                            last_frame = elapsed();
                        }
                    }
                    continue;
                }
                SampleResult::Idle { captured_at } => {
                    pacing_supported = Some(true);
                    let confirmed_idle = action_armed_at
                        .filter(|&posted| wall_now.saturating_duration_since(posted) >= ACTION_IDLE_CONFIRM)
                        .map(|_| wall_now);
                    if pacer.on_idle(wall_now, confirmed_idle.or(captured_at)) == PaceDecision::SendNow {
                        pacer.note_attempt(wall_now);
                        let prev_cap = c.last_frame_captured_at();
                        let res = if confirmed_idle.is_some() {
                            c.capture_idle_confirm()
                        } else {
                            c.capture_once()
                        };
                        let sent = res.map_err(|e| format!("{e} (capture refresh, task text already sent)"))?;
                        if c.stopped() {
                            return Ok(());
                        }
                        if sent {
                            let done = Instant::now();
                            let sent_cap = c.last_frame_captured_at();
                            pacer.note_sent(done, sent_cap);
                            if !pacer.has_action_boundary() || (confirmed_idle.is_some() && sent_cap == prev_cap) {
                                action_armed_at = None;
                            }
                            last_frame = elapsed();
                        }
                    }
                    continue;
                }
            }
        }

        if paint.due(now)
            || now.saturating_sub(last_frame) >= HEARTBEAT_FRAME_INTERVAL
            || (now.saturating_sub(last_frame) >= CHANGE_FRAME_INTERVAL && c.has_pending_frame())
        {
            c.capture_once()
                .map_err(|e| format!("{e} (capture refresh, task text already sent)"))?;
            if c.stopped() {
                return Ok(());
            }
            last_frame = elapsed();
        }
    }
    Err(format!(
        "timed out before the task ended (client limit: {}s). To wait longer, increase --seconds on the client",
        budget.as_secs()
    ))
}

/// Hold the session open with no task of its own, so another driver (the MCP
/// `freefall_observe`/`freefall_act` tools, the app) can use this client's
/// captures, element table and input. Frames keep flowing about once a
/// second like they do while a task runs, and Esc twice still stops
/// everything. Ends `Ok` when the budget runs out — staying that long was
/// the goal, not a timeout.
fn stay_connected<T: Transport>(
    c: &mut Client<T>,
    budget: Duration,
    mut elapsed: impl FnMut() -> Duration,
) -> Result<(), String> {
    let mut last_frame = Duration::ZERO;
    let mut last_state_sync = Instant::now();
    loop {
        let remaining = budget.saturating_sub(elapsed());
        if remaining.is_zero() {
            return Ok(());
        }
        c.poll_user()?;
        if c.stopped() {
            return Ok(());
        }
        let wait = if c.has_pending_inspect() {
            Duration::ZERO
        } else {
            remaining.min(Duration::from_millis(100))
        };
        c.pump(wait)?;
        if c.stopped() {
            return Ok(()); // Esc twice while a batch ran
        }
        let now = elapsed();
        if now >= budget {
            return Ok(());
        }
        let wall_now = Instant::now();
        if wall_now.saturating_duration_since(last_state_sync) >= STATE_SYNC_INTERVAL {
            last_state_sync = wall_now;
            let _ = c.sync_state();
        }
        if let Some(max_edge) = c.take_pending_inspect() {
            let sent = c
                .capture_inspect(max_edge)
                .map_err(|e| format!("{e} (--stay refresh)"))?;
            if c.stopped() {
                return Ok(());
            }
            if sent {
                last_frame = elapsed();
                continue;
            }
        }
        if now.saturating_sub(last_frame) >= Duration::from_secs(1) {
            c.capture_once().map_err(|e| format!("{e} (--stay refresh)"))?;
            if c.stopped() {
                return Ok(());
            }
            last_frame = elapsed();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_first_printed_reply_can_unblock_the_last_task_event() {
        use crate::protocol::{encode, ev};
        use crate::transport::mem_pair;
        use serde_json::json;

        let (client, mut peer) = mem_pair();
        let mut c = Client::new(ClientConfig::new("test"), client, fakes::backends().0);
        let mut out = Report::default();
        peer.send_text(encode(ev::SAY, None, 1.0, 1, &json!({"text": "rain"})))
            .unwrap();
        let tx = out
            .start(move |line| {
                assert_eq!(line, "say: rain");
                let end = json!({"task_id": 1, "title": "forecast", "state": "done"});
                peer.send_text(encode(ev::TASK_UPDATED, None, 2.0, 2, &end)).unwrap();
                Ok(())
            })
            .unwrap();
        let start = Instant::now();
        wait_for_task_with_live(
            &mut c,
            "forecast",
            false,
            Duration::from_secs(5),
            || start.elapsed(),
            Some(tx),
        )
        .unwrap();
        assert!(c.said.is_empty());
        out.finish(|_| panic!("already printed")).unwrap();
    }

    #[test]
    fn a_temporary_full_pipe_resumes_without_another_reply() {
        let (tx, rx) = sync_channel(1);
        tx.try_send("already queued".to_string()).unwrap();
        let mut pending = vec!["first".to_string(), "second".to_string()];
        offer_replies(&mut pending, &tx);
        assert_eq!(rx.try_recv().unwrap(), "already queued");
        offer_replies(&mut pending, &tx);
        assert_eq!(rx.try_recv().unwrap(), "first");
        assert_eq!(pending, ["second"]);
        offer_replies(&mut pending, &tx);
        assert_eq!(rx.try_recv().unwrap(), "second");
        assert!(pending.is_empty());
        drop(rx);
        pending.push("last".into());
        offer_replies(&mut pending, &tx);
        assert_eq!(pending, ["last"]);
    }

    #[test]
    fn a_burst_never_drains_the_entire_history_in_one_poll() {
        let (tx, rx) = sync_channel(REPLY_BURST + 1);
        let mut lines: Vec<_> = (0..=REPLY_BURST).map(|n| n.to_string()).collect();
        offer_replies(&mut lines, &tx);
        assert_eq!(lines, [REPLY_BURST.to_string()]);
        for n in 0..REPLY_BURST {
            assert_eq!(rx.try_recv().unwrap(), n.to_string());
        }
    }

    #[test]
    fn backpressure_keeps_the_remaining_replies_in_order_on_failure() {
        use crate::protocol::{encode, ev};
        use crate::transport::mem_pair;
        use serde_json::json;

        let (client, mut peer) = mem_pair();
        let mut c = Client::new(ClientConfig::new("test"), client, fakes::backends().0);
        let (tx, rx) = sync_channel(1);
        tx.try_send("one".to_string()).unwrap();
        for (i, text) in ["two", "two", "three"].iter().enumerate() {
            peer.send_text(encode(ev::SAY, None, 1.0, i as u64 + 1, &json!({"text": text})))
                .unwrap();
        }
        let end = json!({"task_id": 1, "title": "forecast", "state": "stopped"});
        peer.send_text(encode(ev::TASK_UPDATED, None, 2.0, 4, &end)).unwrap();
        let start = Instant::now();
        let result = wait_for_task_with_live(
            &mut c,
            "forecast",
            false,
            Duration::from_secs(5),
            || start.elapsed(),
            Some(tx),
        );
        assert_eq!(result.unwrap_err(), "task stopped");
        assert_eq!(rx.try_recv().unwrap(), "one");
        assert_eq!(c.said, ["two", "two", "three"]);
    }

    #[test]
    fn a_stalled_terminal_cannot_keep_a_key_down_after_double_escape() {
        use crate::protocol::{encode, ev};
        use crate::safety::{UserEvent, UserEventKind};
        use crate::transport::mem_pair;
        use serde_json::json;

        let (client, mut peer) = mem_pair();
        let (backends, handles) = fakes::backends();
        let mut cfg = ClientConfig::new("stardive-windows/fixture");
        cfg.mode = Mode::Drive;
        let mut c = Client::new(cfg, client, backends);
        let budget = Duration::from_secs(5);
        assert!(c.capture_once().unwrap());
        let hold = json!({"cmds":[{"cmd_id":"c1","line":"hold shift","frame_seq":1,"mode":"drive"}]});
        peer.send_text(encode(ev::COMMANDS, None, 0.0, 1, &hold)).unwrap();
        c.pump(budget).unwrap();
        assert_eq!(handles.posted.borrow().len(), 1);
        let mut out = Report::default();
        let (entered, seen) = sync_channel(1);
        let (release, wait) = sync_channel(1);
        let tx = out
            .start(move |_| {
                entered.send(()).unwrap();
                wait.recv_timeout(budget).unwrap();
                Ok(())
            })
            .unwrap();
        peer.send_text(encode(ev::SAY, None, 1.0, 2, &json!({"text": "forecast"})))
            .unwrap();
        c.set_user_monitor(Box::new(move || {
            if seen.try_recv().is_err() {
                return vec![];
            }
            [0.1, 0.2]
                .map(|t| UserEvent {
                    kind: UserEventKind::KeyDown { escape: true },
                    tag: 0,
                    t,
                })
                .to_vec()
        }));
        let start = Instant::now();
        wait_for_task_with_live(&mut c, "forecast", false, budget, || start.elapsed(), Some(tx)).unwrap();
        assert!(c.stopped());
        assert_eq!(handles.posted.borrow().last().unwrap().1.to_string(), "key_up shift");
        assert!(c.release_input().is_empty());
        drop(c);
        release.send(()).unwrap();
        out.finish(|_| panic!("no pending lines")).unwrap();
    }

    #[test]
    fn grouped_output_keeps_the_desktop_order_without_a_writer() {
        let mut report = Report::default();
        let grouped = Terminal(&mut report).grouped();
        assert!(grouped.0.start(|_| panic!("no live writer")).is_none());
    }

    #[test]
    fn late_output_failure_preserves_the_primary_error() {
        let result = with_stdout(|terminal| {
            let sender = terminal.0.start(|_| Err(io::ErrorKind::BrokenPipe.into())).unwrap();
            sender.send("first".into()).unwrap();
            Err(ANOTHER_FREEFALL.into())
        });
        let err = result.unwrap_err();
        assert!(err.starts_with(ANOTHER_FREEFALL) && err.contains("stdout:"));
    }

    #[test]
    fn a_broken_reply_writer_is_reported_even_if_the_task_finishes() {
        let mut out = Report::default();
        let tx = out.start(|_| Err(io::ErrorKind::BrokenPipe.into())).unwrap();
        tx.send("reply".into()).unwrap();
        drop(tx);
        assert!(out.finish(|_| Ok(())).unwrap_err().starts_with("stdout:"));
    }

    #[test]
    fn failed_startup_output_neither_shares_nor_submits() {
        let (url, peer) = stub_brain(anthropic_brain());
        let args = parse_args(&s(&["--fake", "--brain", &url, "--text", "forecast"])).unwrap();
        let result = run_session(
            "stardive-linux/fixture",
            &args,
            fakes::backends().0,
            RunHooks::fake(),
            |_| Err(io::ErrorKind::BrokenPipe.into()),
            None,
        );
        assert!(result.unwrap_err().starts_with("stdout:"));
        let got = peer.join().unwrap();
        assert_eq!(got.frames, 0);
        assert!(!got.kinds.iter().any(|k| k == crate::protocol::ev::INPUT_TEXT_APPEND));
    }

    #[test]
    fn a_stop_before_sharing_applies_with_or_without_a_prompt() {
        use crate::safety::{UserEvent, UserEventKind};
        use crate::transport::{Incoming, mem_pair};

        let created = serde_json::from_value(serde_json::json!({"session":"s", "brain":"fixture"})).unwrap();
        for (prompt, yes) in [(true, false), (false, true), (false, false)] {
            let (wire, mut peer) = mem_pair();
            let (backends, handles) = fakes::backends();
            let mut client = Client::new(ClientConfig::new("fixture"), wire, backends);
            let mut gate = (prompt || yes).then(|| consent::Gate::new(None, yes, Box::new(|_| Some("yes".into()))));
            let mut events = vec![];
            for t in [1.0, 1.1] {
                events.push(UserEvent {
                    kind: UserEventKind::KeyDown { escape: true },
                    tag: 0,
                    t,
                });
            }
            client.set_user_monitor(Box::new(move || std::mem::take(&mut events)));
            assert!(!ready_to_share(&mut client, gate.as_mut(), &created, DEFAULT_BRAIN_URL, &mut |_| {}).unwrap());
            assert!(client.stopped());
            assert_eq!(*handles.grabs.borrow(), 0);
            assert!(handles.ax_reads.borrow().is_empty() && handles.posted.borrow().is_empty());
            let Some(Incoming::Text(line)) = peer.recv(Duration::ZERO).unwrap() else {
                panic!("missing stop notification");
            };
            let msg: serde_json::Value = serde_json::from_str(&line).unwrap();
            assert_eq!(msg["type"], "computer.input.nack");
            assert_eq!(msg["data"]["scope"], "escape");
            assert!(peer.recv(Duration::ZERO).unwrap().is_none());
        }
    }

    #[test]
    fn log_lines_prefix_each_line_and_count_repeats() {
        // public #907: a hidden Private-mode target logs one refusal per
        // capture; the exit print says it once with a count.
        let log = [
            "no frame: NoTargetWindow",
            "no frame: NoTargetWindow",
            "brain error x: y",
            "no frame: NoTargetWindow",
        ];
        assert_eq!(
            log_lines("log", log.map(String::from)),
            [
                "log: no frame: NoTargetWindow (x2)",
                "log: brain error x: y",
                "log: no frame: NoTargetWindow",
            ]
        );
        assert!(log_lines("capture", Vec::new()).is_empty());
    }

    #[test]
    fn a_session_with_an_owner_token_needs_the_brains_matching_proof() {
        use crate::protocol::{encode, ev};
        use crate::transport::{Incoming, mem_pair};
        use serde_json::{Value, json};

        let token = "k".repeat(64);
        // `answer`: what the brain puts in owner_proof for the nonce it got.
        let start = |answer: fn(&str, &str) -> Option<String>| {
            let (transport, mut brain) = mem_pair();
            let brain_token = token.clone();
            let brain_side = std::thread::spawn(move || {
                let Ok(Some(Incoming::Text(create))) = brain.recv(Duration::from_secs(5)) else {
                    panic!("no session.create");
                };
                let create: Value = serde_json::from_str(&create).unwrap();
                let data = &create["data"];
                let nonce = data["owner_nonce"].as_str().unwrap().to_string();
                assert_eq!(nonce.len(), 64);
                assert_eq!(
                    data["owner_proof"].as_str().unwrap(),
                    owner::proof(&brain_token, owner::Role::App, &nonce),
                    "the client proves the token, never sends it"
                );
                assert!(!create.to_string().contains(&brain_token));
                let mut created = json!({"session": "s_1", "brain": "test"});
                if let Some(p) = answer(&brain_token, &nonce) {
                    created["owner_proof"] = p.into();
                }
                brain
                    .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &created))
                    .unwrap();
            });
            let mut cfg = ClientConfig::new("test");
            cfg.owner_token = Some(token.clone());
            let mut c = Client::new(cfg, transport, fakes::backends().0);
            let result = c.start(Duration::from_secs(5)).map(|_| ());
            brain_side.join().unwrap();
            result
        };
        assert_eq!(start(|t, n| Some(owner::proof(t, owner::Role::Brain, n))), Ok(()));
        let not_ours = Err(crate::session::NOT_OURS.to_string());
        assert_eq!(start(|_, _| None), not_ours, "a brain without the token");
        // The app's proof sent back (a replay) is not the brain's.
        assert_eq!(start(|t, n| Some(owner::proof(t, owner::Role::App, n))), not_ours);
    }

    #[test]
    fn nothing_the_brain_sends_before_its_proof_is_acted_on() {
        use crate::protocol::{encode, ev};
        use crate::transport::{Incoming, mem_pair};
        use serde_json::{Value, json};

        let token = "k".repeat(64);
        let (transport, mut brain) = mem_pair();
        let brain_token = token.clone();
        let brain_side = std::thread::spawn(move || {
            let Ok(Some(Incoming::Text(create))) = brain.recv(Duration::from_secs(5)) else {
                panic!("no session.create");
            };
            let create: Value = serde_json::from_str(&create).unwrap();
            let nonce = create["data"]["owner_nonce"].as_str().unwrap().to_string();
            // Before session.created: a click, an element query and a
            // confirmation. A brain that is not ours must not get any of them run.
            let click = json!({"cmds": [{"cmd_id": "c_1", "line": "click 10 10", "mode": "background"}]});
            brain
                .send_text(encode(ev::COMMANDS, Some("s_1"), 0.0, 1, &click))
                .unwrap();
            let query = json!({"query_id": "q_1"});
            brain
                .send_text(encode(ev::AX_QUERY, Some("s_1"), 0.0, 2, &query))
                .unwrap();
            let confirm = json!({"confirm_id": "k_1", "summary": "send it", "countdown_s": 5.0});
            brain
                .send_text(encode(ev::CONFIRM_REQUEST, Some("s_1"), 0.0, 3, &confirm))
                .unwrap();
            let proof = owner::proof(&brain_token, owner::Role::Brain, &nonce);
            let created = json!({"session": "s_1", "brain": "test", "owner_proof": proof});
            brain
                .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 4, &created))
                .unwrap();
            // Everything the client sent after its session.create.
            let mut sent = Vec::new();
            while let Ok(Some(Incoming::Text(t))) = brain.recv(Duration::from_millis(300)) {
                sent.push(t);
            }
            sent
        });
        let (backends, h) = fakes::backends();
        let mut cfg = ClientConfig::new("test");
        cfg.owner_token = Some(token);
        cfg.mode = Mode::Drive;
        cfg.confirm = crate::safety::ConfirmPolicy::Approve;
        let mut c = Client::new(cfg, transport, backends);
        let created = c.start(Duration::from_secs(5)).unwrap();
        assert_eq!(created.session, "s_1");
        drop(c);
        let sent = brain_side.join().unwrap();
        assert!(sent.is_empty(), "nothing went back to the brain: {sent:?}");
        assert!(h.posted.borrow().is_empty(), "no input was posted");
        assert!(h.ax_reads.borrow().is_empty(), "no element table was read");
    }

    #[test]
    fn a_brain_that_serves_another_freefall_is_named_plainly() {
        use crate::session::ANOTHER_FREEFALL;
        assert_eq!(exit_code(Err(ANOTHER_FREEFALL.into())), ANOTHER_FREEFALL_EXIT);
        assert_eq!(exit_code(Err("cannot reach the brain: refused".into())), 1);
    }

    fn s(v: &[&str]) -> Vec<String> {
        v.iter().map(|x| x.to_string()).collect()
    }

    /// What a stub brain received: frames, and the kinds of text messages.
    struct Received {
        frames: usize,
        kinds: Vec<String>,
    }

    /// A WebSocket brain on a free loopback port that answers
    /// `session.created` with `created` and ends any task at once.
    fn stub_brain(created: serde_json::Value) -> (String, std::thread::JoinHandle<Received>) {
        use crate::protocol::{encode, ev};
        use tungstenite::Message;

        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("ws://{}/v1/session", listener.local_addr().unwrap());
        let handle = std::thread::spawn(move || {
            let (stream, _) = listener.accept().unwrap();
            stream.set_read_timeout(Some(Duration::from_secs(10))).unwrap();
            let mut ws = tungstenite::accept(stream).unwrap();
            let mut got = Received {
                frames: 0,
                kinds: Vec::new(),
            };
            while let Ok(msg) = ws.read() {
                match msg {
                    Message::Binary(_) => got.frames += 1,
                    Message::Text(text) => {
                        let v: serde_json::Value = serde_json::from_str(&text).unwrap();
                        let kind = v["type"].as_str().unwrap_or_default().to_string();
                        let reply = match kind.as_str() {
                            ev::SESSION_CREATE => Some(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &created)),
                            ev::INPUT_TEXT_APPEND => {
                                let title = v["data"]["text"].as_str().unwrap();
                                let task = serde_json::json!({"task_id": 1, "state": "done", "title": title});
                                Some(encode(ev::TASK_UPDATED, Some("s_1"), 1.0, 2, &task))
                            }
                            _ => None,
                        };
                        got.kinds.push(kind);
                        if let Some(reply) = reply {
                            ws.send(Message::text(reply)).unwrap();
                        }
                    }
                    Message::Close(_) => break,
                    _ => {}
                }
            }
            got
        });
        (url, handle)
    }

    fn anthropic_brain() -> serde_json::Value {
        serde_json::json!({
            "session": "s_1", "brain": "freefall/0.2",
            "provider": "anthropic:claude-sonnet-5", "decider": "local", "stt": "off", "voice_local": false
        })
    }

    /// The hooks of a real run, with a consent gate that answers `answers`
    /// in order and records each question.
    fn real_hooks(
        path: &std::path::Path,
        answers: &[Option<&str>],
    ) -> (RunHooks, std::rc::Rc<std::cell::RefCell<Vec<String>>>) {
        let asked = std::rc::Rc::new(std::cell::RefCell::new(Vec::new()));
        let log = asked.clone();
        let mut answers: Vec<Option<String>> = answers.iter().rev().map(|a| a.map(String::from)).collect();
        let gate = consent::Gate::new(
            Some(path.to_path_buf()),
            false,
            Box::new(move |q: &str| {
                log.borrow_mut().push(q.to_string());
                answers.pop().flatten()
            }),
        );
        let hooks = RunHooks {
            consent: Some(gate),
            ..RunHooks::fake()
        };
        (hooks, asked)
    }

    fn consent_file(name: &str) -> std::path::PathBuf {
        let dir = std::env::temp_dir().join(format!("freefall-runner-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        dir.join(consent::FILE)
    }

    #[test]
    fn a_bare_launch_connects_and_sends_no_frame() {
        // The Linux menu entry runs `freefall` with no arguments: it used to
        // send one full-screen frame before looking at --text.
        let (url, brain) = stub_brain(anthropic_brain());
        let a = parse_args(&s(&["--brain", &url])).unwrap();
        let path = consent_file("bare");
        let (hooks, asked) = real_hooks(&path, &[]);
        let mut out = Vec::new();
        run_with_output("test", &a, fakes::backends().0, hooks, |l| out.push(l)).unwrap();
        let got = brain.join().unwrap();
        assert_eq!(got.frames, 0, "{out:?}");
        assert_eq!(got.kinds, [crate::protocol::ev::SESSION_CREATE]);
        assert!(
            out.iter().any(|l| l.starts_with("connected, no screen sent")),
            "{out:?}"
        );
        assert!(asked.borrow().is_empty(), "nothing to consent to");
    }

    #[test]
    fn a_real_run_names_the_recipients_and_waits_for_a_yes_before_the_first_frame() {
        let path = consent_file("ask");
        let args = |url: &str| parse_args(&s(&["--brain", url, "--text", "hi", "--seconds", "5"])).unwrap();

        // No one answers (no terminal): no frame, no request.
        let (url, brain) = stub_brain(anthropic_brain());
        let (hooks, asked) = real_hooks(&path, &[None]);
        let err = run_with_output("test", &args(&url), fakes::backends().0, hooks, |_| {}).unwrap_err();
        let got = brain.join().unwrap();
        assert!(err.starts_with("no screen sent"), "{err}");
        assert_eq!(got.frames, 0);
        assert_eq!(got.kinds, [crate::protocol::ev::SESSION_CREATE]);
        assert!(asked.borrow()[0].contains("to Anthropic"), "{:?}", asked.borrow());
        assert!(!path.exists());

        // Enter: the frame and the request go out, and the yes is kept.
        let (url, brain) = stub_brain(anthropic_brain());
        let (hooks, _) = real_hooks(&path, &[Some("\n")]);
        let mut out = Vec::new();
        run_with_output("test", &args(&url), fakes::backends().0, hooks, |l| out.push(l)).unwrap();
        let got = brain.join().unwrap();
        assert!(got.frames >= 1, "{out:?}");
        assert!(out.contains(&"consent: accepted for Anthropic".to_string()), "{out:?}");

        // The same recipients on the next run: no question.
        let (url, brain) = stub_brain(anthropic_brain());
        let (hooks, asked) = real_hooks(&path, &[]);
        run_with_output("test", &args(&url), fakes::backends().0, hooks, |_| {}).unwrap();
        assert!(brain.join().unwrap().frames >= 1);
        assert!(asked.borrow().is_empty());

        // A hosted safety check adds OpenAI: ask again before any frame.
        let mut more = anthropic_brain();
        more["decider"] = "openai:gpt-6-luna".into();
        let (url, brain) = stub_brain(more);
        let (hooks, asked) = real_hooks(&path, &[Some("n\n")]);
        let err = run_with_output("test", &args(&url), fakes::backends().0, hooks, |_| {}).unwrap_err();
        assert_eq!(err, "no screen sent: you did not accept");
        assert_eq!(brain.join().unwrap().frames, 0);
        assert!(asked.borrow()[0].contains("OpenAI is new"), "{:?}", asked.borrow());
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
    }

    #[test]
    fn model_options_explain_where_to_select_the_provider() {
        for flag in ["--provider", "--model"] {
            for arg in [flag.to_owned(), format!("{flag}=sample-value")] {
                let err = parse_args(&s(&["--fake", &arg, "sample-value"])).unwrap_err();
                assert!(err.contains("Raixis account"));
                assert!(err.contains("--provider raixis:MODEL"));
                assert!(!err.contains("PROVIDER:MODEL"));
                assert!(err.contains("--brain URL"));
                assert!(err.contains(USAGE));
                assert!(!err.contains("sample-value"));
                let a = parse_args(&s(&["--text", &arg])).unwrap();
                assert_eq!(a.text.as_deref(), Some(arg.as_str()));
            }
        }
    }

    #[test]
    fn yes_is_a_flag() {
        assert!(parse_args(&s(&["--yes"])).unwrap().yes);
        assert!(!parse_args(&s(&[])).unwrap().yes);
    }

    #[test]
    fn a_refused_request_ends_at_once_with_the_brains_words() {
        use crate::protocol::{encode, ev};
        use crate::transport::mem_pair;
        use serde_json::json;

        let cases = [
            (
                "stardive-windows/0.2",
                "missing_key",
                "No key for OpenRouter. Run setx OPENROUTER_API_KEY <your key> in a terminal, then start StarDive again.",
            ),
            (
                "stardive-linux/0.2",
                "missing_key",
                "No key for OpenRouter. Run export OPENROUTER_API_KEY=<your key>, then start StarDive from that terminal.",
            ),
        ];
        for (client, code, message) in cases {
            let (transport, mut brain) = mem_pair();
            let mut c = Client::new(ClientConfig::new(client), transport, fakes::backends().0);
            let created = json!({"session": "s_1", "brain": "test"});
            brain
                .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &created))
                .unwrap();
            c.start(Duration::from_secs(1)).unwrap();
            let error = json!({"code": code, "message": message});
            brain.send_text(encode(ev::ERROR, Some("s_1"), 1.0, 2, &error)).unwrap();
            // The clock stands still for a few reads: without the fix the
            // loop waits out the whole budget and says "timed out".
            let budget = Duration::from_secs(30);
            let mut clock = [0, 0, 0, 0].into_iter().map(Duration::from_secs);
            let outcome = wait_for_task(&mut c, "test", budget, || clock.next().unwrap_or(budget));
            assert_eq!(outcome, Err(message.to_string()), "{client} {code}");
        }
    }

    #[test]
    fn initial_capture_failure_sends_no_task_text() {
        for (option, value, stage) in [
            ("--text", "fixture task", "initial capture, task text not sent"),
            ("--stay", "2", "initial --stay capture"),
        ] {
            let (url, brain) = stub_brain(anthropic_brain());
            let args = parse_args(&s(&["--brain", &url, option, value])).unwrap();
            let mut backends = fakes::backends().0;
            let mut capture = fakes::FakeCapture::new();
            capture.display.id = 2; // Display 1 is unavailable.
            backends.capture = Box::new(capture);
            let error = run("test", &args, backends).unwrap_err();
            let got = brain.join().unwrap();
            assert_eq!(got.kinds, [crate::protocol::ev::SESSION_CREATE]);
            assert_eq!(got.frames, 0);
            assert_eq!(error, format!("unknown display ({stage})"));
        }
    }

    #[test]
    fn capture_refresh_failure_distinguishes_stay_from_a_sent_task() {
        use crate::transport::mem_pair;

        for stay in [false, true] {
            let (transport, mut brain) = mem_pair();
            let mut c = Client::new(ClientConfig::new("test"), transport, fakes::backends().0);
            assert!(c.capture_once().unwrap());
            c.cfg.scope = CaptureScope::FullScreen { display: 2 };
            brain.send_binary(Vec::new()).unwrap(); // Let the first read reach the refresh check.
            let budget = Duration::from_secs(2);
            let mut ticks = [0, 1].into_iter().map(Duration::from_secs);
            let elapsed = || ticks.next().unwrap_or(budget);
            if stay {
                let error = stay_connected(&mut c, budget, elapsed).unwrap_err();
                assert_eq!(error, "unknown display (--stay refresh)");
            } else {
                c.send_text("fixture task").unwrap();
                let error = wait_for_task(&mut c, "fixture task", budget, elapsed).unwrap_err();
                assert_eq!(error, "unknown display (capture refresh, task text already sent)");
            }
        }
    }

    #[test]
    fn a_pending_paint_check_bounds_the_next_read() {
        use crate::protocol::{encode, ev};
        use crate::safety::{UserEvent, UserEventKind};
        use crate::transport::Incoming;
        use serde_json::json;
        use std::cell::{Cell, RefCell};
        use std::collections::VecDeque;
        use std::rc::Rc;

        struct Script<'a> {
            now: &'a Cell<Duration>,
            frames: &'a RefCell<Vec<Duration>>,
            events: VecDeque<(Duration, String)>,
        }
        impl Transport for Script<'_> {
            fn send_text(&mut self, _: String) -> Result<(), String> {
                Ok(())
            }
            fn send_binary(&mut self, _: Vec<u8>) -> Result<(), String> {
                self.frames.borrow_mut().push(self.now.get());
                Ok(())
            }
            fn recv(&mut self, timeout: Duration) -> Result<Option<Incoming>, String> {
                let until = self.now.get() + timeout;
                if self.events.front().is_some_and(|(at, _)| *at <= until) {
                    let (at, message) = self.events.pop_front().unwrap();
                    self.now.set(at);
                    return Ok(Some(Incoming::Text(message)));
                }
                assert!(!timeout.is_zero(), "the synthetic clock must advance");
                self.now.set(until);
                Ok(None)
            }
        }

        let ms = Duration::from_millis;
        for (reports, end, stop) in [
            (&[][..], 600, false),
            (&[79, 358][..], 600, false),
            (&[][..], 80, false), // terminal message and paint are due together
            (&[][..], 90, true),  // double Escape arrived during the read
        ] {
            let now = Rc::new(Cell::new(Duration::ZERO));
            let frames = RefCell::new(Vec::new());
            let input = json!({"cmds": [{"cmd_id":"c1", "frame_seq":1, "line":"click 10 10", "mode":"drive"}]});
            let mut events = VecDeque::from([(ms(0), encode(ev::COMMANDS, None, 0.0, 1, &input))]);
            for &at in reports {
                events.push_back((
                    ms(at),
                    encode(ev::CLOCK_REPORT, None, 0.0, at, &json!({"cmd_id": "c1"})),
                ));
            }
            let task = json!({"task_id":1, "state":"done", "title":"fixture"});
            events.push_back((ms(end), encode(ev::TASK_UPDATED, None, 0.0, end, &task)));
            let wire = Script {
                now: &now,
                frames: &frames,
                events,
            };
            let mut cfg = ClientConfig::new("stardive-windows/fixture");
            cfg.owner_token = Some("fixture".into());
            cfg.mode = Mode::Drive;
            cfg.scope = CaptureScope::FullScreen { display: 1 };
            let mut c = Client::new(cfg, wire, fakes::backends().0);
            assert!(c.capture_once().unwrap());
            if stop {
                let clock = Rc::clone(&now);
                let mut keys = Vec::from([0.05, 0.079].map(|t| UserEvent {
                    kind: UserEventKind::KeyDown { escape: true },
                    tag: 0,
                    t,
                }));
                c.set_user_monitor(Box::new(move || {
                    if clock.get() >= ms(79) {
                        std::mem::take(&mut keys)
                    } else {
                        vec![]
                    }
                }));
            }
            wait_for_task(&mut c, "fixture", ms(1000), || now.get()).unwrap();
            assert_eq!(c.stopped(), stop);
            if stop || end == 80 {
                assert_eq!(&*frames.borrow(), &[ms(0)]);
            } else {
                assert_eq!(&*frames.borrow(), &[ms(0), ms(80), ms(360)]);
            }
        }
    }

    #[test]
    fn input_refresh_is_bounded_and_coalesces_bursts() {
        let mut paint = PaintChecks::default();
        let ms = Duration::from_millis;
        assert!(!paint.due(ms(0)));
        paint.posted(ms(10));
        paint.posted(ms(50));
        assert!(!paint.due(ms(89)));
        assert!(paint.due(ms(90)));
        assert!(!paint.due(ms(369)));
        assert!(paint.due(ms(370)));
        assert!(!paint.due(ms(1000)));
        paint.posted(ms(1100));
        assert!(paint.due(ms(1180)));
        paint.posted(ms(1190));
        assert!(paint.due(ms(1270)));
    }

    #[test]
    fn change_gated_capture_pushes_at_250ms_and_stays_quiet_when_idle() {
        use crate::protocol::{encode, ev};
        use crate::transport::mem_pair;
        use serde_json::json;

        let (client_t, mut brain_t) = mem_pair();
        let (backends, h) = fakes::backends();
        let cfg = ClientConfig::new("stardive-windows/0.2");
        let mut c = Client::new(cfg, client_t, backends);
        let created = json!({"session": "s_1", "brain": "test/0.1"});
        brain_t
            .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &created))
            .unwrap();
        c.start(Duration::from_secs(1)).unwrap();
        c.capture_once().unwrap();
        assert_eq!(*h.grabs.borrow(), 1);

        // Pending frame at 250ms triggers an immediate capture; at 500ms with no
        // pending frame nothing is captured; at 1250ms (1s heartbeat) it refreshes.
        let ms = Duration::from_millis;
        let budget = ms(1500);
        let pending = h.pending.clone();
        let mut ticks = [ms(0), ms(250), ms(250), ms(500), ms(500), ms(1250), ms(1250), ms(1500)].into_iter();
        let mut step = 0usize;
        let _ = wait_for_task(&mut c, "test", budget, || {
            let t = ticks.next().unwrap_or(budget);
            step += 1;
            if step == 2 {
                *pending.borrow_mut() = true;
            }
            t
        });
        // Initial grab (1) + 250ms changed grab (1) + 1250ms 1s-heartbeat grab (1) = 3.
        assert_eq!(*h.grabs.borrow(), 3);
    }

    #[test]
    fn a_busy_run_ends_on_its_own_final_state_at_idle() {
        use crate::protocol::{encode, ev};
        use serde_json::json;

        let task = |id, state| {
            let data = json!({"task_id": id, "state": state, "title": "same"});
            BrainEvent::parse(&encode(ev::TASK_UPDATED, Some("s"), 1.0, 1, &data)).unwrap()
        };
        let label = |s| BrainEvent::parse(&encode(ev::LABEL_UPDATED, Some("s"), 1.0, 1, &json!({"label": s}))).unwrap();
        for (state, expected) in [("done", Ok(())), ("stopped", Err("task stopped".into()))] {
            let mut run = RunEnd::new("same");
            assert_eq!(run.see(&label("Listening")), None);
            assert_eq!(run.see(&task(1, "active")), None);
            assert_eq!(run.see(&label("Thinking")), None);
            assert_eq!(run.see(&task(2, "active")), None);
            assert_eq!(run.see(&task(2, "done")), None);
            assert_eq!(run.see(&task(1, "done")), None); // An early planner update, before its final answer.
            assert_eq!(run.see(&task(1, state)), None);
            assert_eq!(run.see(&task(2, "queued")), None);
            assert_eq!(run.see(&label("Listening")), Some(expected));
        }
        // A peer with no busy label or origin may start with the terminal update.
        assert_eq!(RunEnd::new("same").see(&task(1, "done")), Some(Ok(())));
    }

    #[test]
    fn an_mcp_task_cannot_claim_the_submitted_title() {
        use crate::protocol::{encode, ev};
        use serde_json::json;

        let mut run = RunEnd::new("same");
        let mut see = |kind, data| run.see(&BrainEvent::parse(&encode(kind, Some("s"), 1.0, 1, &data)).unwrap());
        for state in ["active", "done"] {
            let data = json!({"task_id": 1, "state": state, "title": "same", "origin": "model"});
            assert_eq!(see(ev::TASK_UPDATED, data), None);
        }
        let user = json!({"task_id": "2", "state": "done", "title": "same", "origin": "user"});
        assert_eq!(see(ev::TASK_UPDATED, user), Some(Ok(())));
    }

    #[test]
    fn live_text_run_ends_on_idle_label_or_task_error() {
        use crate::protocol::{encode, ev};
        use serde_json::json;

        let label = |s| BrainEvent::parse(&encode(ev::LABEL_UPDATED, Some("s"), 1.0, 1, &json!({"label": s}))).unwrap();
        let mut run = RunEnd::for_live_text("click send", true);
        assert_eq!(run.see(&label("Listening")), None);
        assert_eq!(run.see(&label("Thinking")), None);
        assert_eq!(run.see(&label("Working")), None);
        assert_eq!(run.see(&label("Listening")), Some(Ok(())));

        let mut paused = RunEnd::for_live_text("click send", true);
        assert_eq!(paused.see(&label("Working")), None);
        assert_eq!(paused.see(&label("Paused")), Some(Err("task stopped".into())));

        let mut early_paused = RunEnd::for_live_text("click send", true);
        assert_eq!(early_paused.see(&label("Paused")), Some(Err("task stopped".into())));

        let err_data = json!({"code": "task", "message": "out of credits"});
        let err = BrainEvent::parse(&encode(ev::ERROR, Some("s"), 1.0, 2, &err_data)).unwrap();
        let mut failed = RunEnd::for_live_text("click send", true);
        assert_eq!(failed.see(&err), Some(Err("out of credits".into())));

        let mut standard = RunEnd::new("click send");
        assert_eq!(standard.see(&label("Thinking")), None);
        assert_eq!(standard.see(&label("Listening")), None);
        assert_eq!(standard.see(&label("Thinking")), None);
        assert_eq!(standard.see(&label("Paused")), None);
        assert_eq!(standard.see(&err), None);
    }

    #[test]
    fn live_text_takeover_turns_idle_completion_into_task_stopped() {
        use crate::protocol::{encode, ev};
        use crate::safety::{UserEvent, UserEventKind};
        use crate::transport::mem_pair;
        use serde_json::json;

        let (transport, mut brain) = mem_pair();
        let (backends, _) = fakes::backends();
        let mut cfg = ClientConfig::new("test");
        cfg.mode = Mode::Drive;
        let mut c = Client::new(cfg, transport, backends);
        let created = json!({"session": "s_1", "brain": "test"});
        brain
            .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &created))
            .unwrap();
        c.start(Duration::from_secs(1)).unwrap();
        c.capture_once().unwrap();
        let cmds = json!({"cmds": [{"cmd_id": "c1", "line": "wait 500"}]});
        let working = json!({"label": "Working"});
        let listening = json!({"label": "Listening"});
        brain
            .send_text(encode(ev::LABEL_UPDATED, Some("s_1"), 1.0, 2, &working))
            .unwrap();
        brain
            .send_text(encode(ev::COMMANDS, Some("s_1"), 1.0, 3, &cmds))
            .unwrap();
        brain
            .send_text(encode(ev::LABEL_UPDATED, Some("s_1"), 1.1, 4, &listening))
            .unwrap();
        c.set_user_monitor(Box::new(|| {
            vec![UserEvent {
                kind: UserEventKind::KeyDown { escape: false },
                tag: 0,
                t: 1.0,
            }]
        }));
        let budget = Duration::from_secs(5);
        let outcome = wait_for_task_with_live(&mut c, "click send", true, budget, || Duration::ZERO, None);
        assert!(c.interrupted() && !c.stopped());
        assert_eq!(outcome, Err("task stopped".into()));
    }

    #[test]
    fn refresh_only_while_the_task_is_pending() {
        use crate::protocol::{encode, ev};
        use crate::transport::mem_pair;
        use serde_json::json;

        let check = |states: &[&str], seconds, expected, frames| {
            let (transport, mut brain) = mem_pair();
            let (backends, h) = fakes::backends();
            let cfg = ClientConfig::new("test");
            let mut c = Client::new(cfg, transport, backends);
            let created = json!({"session": "s_1", "brain": "test"});
            brain
                .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &created))
                .unwrap();
            c.start(Duration::from_secs(1)).unwrap();
            c.capture_once().unwrap();
            for (i, state) in states.iter().enumerate() {
                let task = json!({"task_id": 1, "state": state, "title": "test"});
                brain
                    .send_text(encode(ev::TASK_UPDATED, Some("s_1"), 1.0, i as u64 + 2, &task))
                    .unwrap();
            }
            // The first read reaches the one-second refresh boundary.
            let budget = Duration::from_secs(seconds);
            let mut clock = [0, 1, 1, 1].into_iter().map(Duration::from_secs);
            let outcome = wait_for_task(&mut c, "test", budget, || clock.next().unwrap_or(budget));
            assert_eq!(outcome, expected);
            assert_eq!(*h.grabs.borrow(), frames);
        };
        check(&["done"], u64::MAX, Ok(()), 1);
        check(&["stopped"], 2, Err("task stopped".into()), 1);
        check(
            &["active"],
            1,
            Err(
                "timed out before the task ended (client limit: 1s). To wait longer, increase --seconds on the client"
                    .into(),
            ),
            1,
        );
        check(&["active", "done"], 2, Ok(()), 2);
    }

    #[test]
    fn stay_checks_the_budget_again_before_refreshing_a_frame() {
        use crate::transport::{Incoming, mem_pair};

        // A single read advances the synthetic clock through the refresh boundary.
        // Count both the initial capture and anything the peer actually receives.
        for (budget_ms, before_ms, after_ms, expected) in
            [(2000, 900, 1000, 2), (1000, 900, 1000, 1), (1000, 901, 1001, 1)]
        {
            let (transport, mut brain) = mem_pair();
            let (backends, h) = fakes::backends();
            let cfg = ClientConfig::new("test");
            let mut c = Client::new(cfg, transport, backends);
            assert!(c.capture_once().unwrap());
            brain.send_binary(Vec::new()).unwrap();
            let budget = Duration::from_millis(budget_ms);
            let mut clock = [before_ms, after_ms].into_iter().map(Duration::from_millis);
            stay_connected(&mut c, budget, || clock.next().unwrap_or(budget)).unwrap();

            let mut frames = 0;
            while let Some(event) = brain.recv(Duration::ZERO).unwrap() {
                if matches!(event, Incoming::Binary(_)) {
                    frames += 1;
                }
            }
            assert_eq!(*h.grabs.borrow(), expected, "after {after_ms} ms of {budget_ms} ms");
            assert_eq!(frames, expected);
        }
    }

    #[test]
    fn stay_keeps_pumping_capturing_and_answering_until_the_budget() {
        use crate::protocol::{encode, ev};
        use crate::transport::{Incoming, mem_pair};
        use serde_json::json;

        let (transport, mut brain) = mem_pair();
        let (backends, h) = fakes::backends();
        let cfg = ClientConfig::new("test");
        let mut c = Client::new(cfg, transport, backends);
        let created = json!({"session": "s_1", "brain": "test"});
        brain
            .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &created))
            .unwrap();
        c.start(Duration::from_secs(1)).unwrap();
        c.capture_once().unwrap();
        // An MCP-style act batch arrives while the client is staying: the
        // command runs and its result goes back on the same socket.
        let cmds = json!({"cmds": [{"cmd_id": "c1", "line": "note \"x\""}]});
        brain
            .send_text(encode(ev::COMMANDS, Some("s_1"), 1.0, 2, &cmds))
            .unwrap();
        let budget = Duration::from_secs(3);
        // elapsed() is read at the top of the loop, for the refresh check,
        // and to record last_frame: seconds 1 and 2 each refresh once.
        let mut clock = [0, 1, 1, 1, 2, 2, 3].into_iter().map(Duration::from_secs);
        let outcome = stay_connected(&mut c, budget, || clock.next().unwrap_or(budget));
        assert_eq!(outcome, Ok(()));
        // One grab per second of staying, plus the one before it.
        assert_eq!(*h.grabs.borrow(), 3);
        let mut replies = Vec::new();
        while let Ok(Some(incoming)) = brain.recv(Duration::ZERO) {
            if let Incoming::Text(t) = incoming {
                replies.push(t);
            }
        }
        assert!(
            replies
                .iter()
                .any(|r| r.contains("computer.command.results") && r.contains("c1"))
        );
    }

    #[test]
    fn stay_is_only_for_a_client_with_no_task_of_its_own() {
        assert_eq!(parse_args(&s(&["--fake", "--stay", "60"])).unwrap().stay, 60);
        assert!(parse_args(&s(&["--text", "hi", "--stay", "60"])).is_err());
        assert!(parse_args(&s(&["--stay"])).is_err());
        assert_eq!(parse_args(&s(&["--fake"])).unwrap().stay, 0);
    }

    /// The platform binaries pick fake backends for a bare connection check;
    /// a stay run is not one — a driver reads its real captures (#163).
    #[test]
    fn a_stay_run_is_not_a_connection_check() {
        assert!(parse_args(&s(&["--fake"])).unwrap().connection_check());
        assert!(parse_args(&s(&[])).unwrap().connection_check());
        assert!(!parse_args(&s(&["--stay", "60"])).unwrap().connection_check());
        assert!(parse_args(&s(&["--stay", "0"])).unwrap().connection_check());
        let task = parse_args(&s(&["--text", "hi", "--stay", "0"])).unwrap();
        assert!(!task.connection_check());
        assert!(!parse_args(&s(&["--text", "hi"])).unwrap().connection_check());
    }

    #[test]
    fn local_help_is_an_option_not_a_text_value() {
        for help in ["-h", "--help"] {
            assert_eq!(parse_cli(&s(&["--fake", help]), "test", "Windows", None), Ok(None));
            assert_eq!(parse_options(&s(&[help, "--stay", "60"])), Ok(None));
            let a = parse_args(&s(&["--text", help])).unwrap();
            assert_eq!(a.text.as_deref(), Some(help));
            assert!(parse_options(&s(&[help, "--bogus"])).is_err());
            assert!(parse_options(&s(&[help, "--mode", "bogus"])).is_err());
        }
        assert!(parse_options(&s(&["--fake", "--version"])).is_err());
    }

    #[test]
    fn drive_is_the_default_and_legacy_modes_are_rejected() {
        let a = parse_args(&s(&["--fake", "--text", "hi"])).unwrap();
        assert_eq!(
            (a.mode, a.fake, a.brain.as_str()),
            (Mode::Drive, true, DEFAULT_BRAIN_URL)
        );
        assert!(parse_args(&s(&["--text", "  "])).is_err());
        assert_eq!(parse_args(&s(&["--mode", "drive"])).unwrap().mode, Mode::Drive);
        assert_eq!(
            parse_args(&s(&["--mode", "background"])).unwrap().mode,
            Mode::Background
        );
        assert!(parse_args(&s(&["--private", "FixtureApp"])).is_err());
        for mode in ["dry-run", "guide"] {
            assert!(parse_args(&s(&["--mode", mode])).is_err(), "{mode} was removed");
        }
        assert!(parse_args(&s(&["--mode"])).is_err());
        assert!(parse_args(&s(&["--bogus"])).is_err());
    }

    #[test]
    fn linux_help_omits_background_mode_while_windows_keeps_it() {
        let linux_help = format_local_help("stardive-linux", "Linux", None);
        assert!(linux_help.contains("[--mode drive]"));
        assert!(!linux_help.contains("drive|background"));
        assert!(!linux_help.contains("  background"));

        let win_help = format_local_help("stardive-windows", "Windows", None);
        assert!(win_help.contains("[--mode drive|background]"));
        assert!(win_help.contains("  background"));

        // Linux parse_cli rejects unknown modes without advertising background,
        // uses LINUX_USAGE on unknown flags, and rejects `--mode background --help`.
        assert_eq!(
            parse_cli(&s(&["--mode", "foo"]), "stardive-linux", "Linux", None)
                .err()
                .as_deref(),
            Some("mode is drive")
        );
        let bad_flag = parse_cli(&s(&["--bogus"]), "stardive-linux", "Linux", None).unwrap_err();
        assert!(bad_flag.contains(LINUX_USAGE) && !bad_flag.contains("drive|background"));
        assert_eq!(
            parse_cli(&s(&["--mode", "background", "--help"]), "stardive-linux", "Linux", None)
                .err()
                .as_deref(),
            Some(LINUX_BACKGROUND_UNSUPPORTED)
        );
        // Unverified non-fake Windows background run fails cleanly with both owner env vars named.
        let unverified = parse_args(&s(&[
            "--mode",
            "background",
            "--text",
            "click ok",
            "--brain",
            "ws://127.0.0.1:1/v1/session",
        ]))
        .unwrap();
        let err = run_with_output(
            "stardive-windows/0.0.29",
            &unverified,
            crate::fakes::backends().0,
            RunHooks::fake(),
            |_| {},
        )
        .unwrap_err();
        assert!(
            err.contains("FREEFALL_OWNER_TOKEN") && err.contains("FREEFALL_OWNER_BRAIN"),
            "unexpected error: {err}"
        );
        // Non-Windows real background run is refused up front.
        let non_win_err = run_with_output(
            "stardive-linux/0.0.29",
            &unverified,
            crate::fakes::backends().0,
            RunHooks::fake(),
            |_| {},
        )
        .unwrap_err();
        assert!(
            non_win_err.contains("only supported on Windows"),
            "unexpected error: {non_win_err}"
        );
        // --fake --mode background with --text or --stay fails fast before opening a session.
        for args in [
            &["--fake", "--mode", "background", "--text", "click ok"][..],
            &["--fake", "--mode", "background", "--stay", "60"][..],
        ] {
            let fake_bg = parse_args(&s(args)).unwrap();
            let fake_err = run_with_output(
                "stardive-windows/0.0.29",
                &fake_bg,
                crate::fakes::backends().0,
                RunHooks::fake(),
                |_| {},
            )
            .unwrap_err();
            assert!(
                fake_err.contains("not supported with --fake"),
                "unexpected error for {args:?}: {fake_err}"
            );
        }
    }

    #[test]
    fn parse_live_max_duration_defaults_unlimited_and_accepts_explicit_override() {
        assert_eq!(parse_live_max_duration(None), None);
        assert_eq!(parse_live_max_duration(Some("")), None);
        assert_eq!(parse_live_max_duration(Some("0")), None);
        assert_eq!(parse_live_max_duration(Some("invalid")), None);
        assert_eq!(parse_live_max_duration(Some("600")), Some(Duration::from_secs(600)));
    }

    #[test]
    fn stay_connected_syncs_client_state_on_half_second_cadence_before_frame_heartbeat() {
        use crate::privacy::{ProcessProbe, TargetBinding};
        use crate::protocol::{Point, encode, ev};
        use crate::transport::{Incoming, mem_pair};
        use serde_json::{Value, json};
        use std::sync::{Arc, Mutex};

        assert_eq!(STATE_SYNC_INTERVAL, Duration::from_millis(500));

        struct DynamicProbe(Arc<Mutex<String>>);
        impl ProcessProbe for DynamicProbe {
            fn start_time(&self, _pid: u32) -> Option<u64> {
                Some(1)
            }
            fn frontmost(&self) -> Option<Option<TargetBinding>> {
                Some(Some(TargetBinding { pid: 9, start_time: 1 }))
            }
            fn frontmost_bundle(&self, _binding: TargetBinding) -> Option<String> {
                Some(self.0.lock().unwrap().clone())
            }
            fn pointer(&self) -> Option<Point> {
                Some(Point { x: 10.0, y: 10.0 })
            }
        }

        let bundle = Arc::new(Mutex::new("explorer.exe".to_string()));
        let (wire, mut peer) = mem_pair();
        let (mut backends, _) = fakes::backends();
        backends.probe = Box::new(DynamicProbe(bundle.clone()));

        let mut cfg = ClientConfig::new("stardive-windows/0.1");
        cfg.mode = Mode::Drive;
        cfg.platform = Some("windows".into());
        let mut client = Client::new(cfg, wire, backends);

        let peer_thread = std::thread::spawn(move || {
            let _ = peer.recv(Duration::from_secs(2));
            peer.send_text(encode(
                ev::SESSION_CREATED,
                Some("s_sync"),
                0.0,
                1,
                &json!({"session": "s_sync", "brain": "test"}),
            ))
            .unwrap();
            peer
        });
        client.start(Duration::from_secs(2)).unwrap();
        let mut peer = peer_thread.join().unwrap();

        // Simulate frontmost app changing to chrome.exe at 150ms while frames stay idle (< 1s heartbeat).
        let bundle_bg = bundle.clone();
        let switcher = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(150));
            *bundle_bg.lock().unwrap() = "chrome.exe".to_string();
        });
        let started = Instant::now();
        stay_connected(&mut client, Duration::from_millis(750), || started.elapsed()).unwrap();
        switcher.join().unwrap();

        let mut bundles = Vec::new();
        while let Ok(Some(Incoming::Text(line))) = peer.recv(Duration::ZERO) {
            let msg: Value = serde_json::from_str(&line).unwrap();
            if msg["type"] == ev::CLIENT_STATE
                && let Some(b) = msg["data"]["frontmost_bundle"].as_str()
            {
                bundles.push(b.to_string());
            }
        }
        assert!(
            bundles.iter().any(|b| b == "chrome.exe"),
            "expected 0.5s periodic sync_state to publish chrome.exe before 1s frame heartbeat, got {bundles:?}"
        );
    }
}
